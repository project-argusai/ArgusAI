"""Local vision model provider (OpenAI-compatible server on this host).

Talks to Ollama, mlx-vlm, LM Studio, or any server that implements
``/v1/chat/completions`` with image inputs. It is not part of the live cloud
fallback chain: ``LocalVLMFallbackService`` uses it to re-describe events
whose cloud analysis failed, with its own time budget.

Privacy: requests go only to the configured base URL. No API key is sent
(a fixed placeholder satisfies the SDK). Images are downscaled before
sending, and nothing from the response body is logged.

Backends (#691 Phase 3 PR5): ``LOCAL_VLM_BACKEND`` picks the server kind,
``ollama`` (default, today's behaviour, requests unchanged) or ``mlx``
(``mlx_vlm.server``). Both speak ``/v1/chat/completions``; they differ in the
health endpoint (Ollama ``/api/tags``, mlx-vlm ``/v1/models``).
``LOCAL_VLM_RESPONSE_FORMAT`` picks ``json_object`` (default) or
``json_schema``. A server that rejects ``json_schema`` is retried once with
``json_object`` and then stays on ``json_object`` for that provider.
"""

from __future__ import annotations

import base64
import copy
import io
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

from PIL import Image

from .base import AIProviderBase, resolve_request_timeout
from .quota_aware_client import LOCAL_PROVIDER_API_KEY, build_openai_client
from app.services.ai_types import AIResult
from app.services.identification import DESCRIPTION_MAX_OUTPUT_TOKENS
from app.services.ocr_service import OCRResult
from app.services.prompt_templates import MULTI_FRAME_SYSTEM_PROMPT

logger = logging.getLogger(__name__)

LOCAL_PROVIDER_NAME = "local"
DEFAULT_LOCAL_TIMEOUT_S = 60.0
# Small local models drift with sampling; ArgusAI wants stable JSON.
LOCAL_TEMPERATURE = 0.2
EMPTY_SCENE_DESCRIPTION = "No person, vehicle, animal, or package is visible."

BACKEND_OLLAMA = "ollama"
BACKEND_MLX = "mlx"
LOCAL_VLM_BACKENDS = (BACKEND_OLLAMA, BACKEND_MLX)
FORMAT_JSON_OBJECT = "json_object"
FORMAT_JSON_SCHEMA = "json_schema"
LOCAL_VLM_RESPONSE_FORMATS = (FORMAT_JSON_OBJECT, FORMAT_JSON_SCHEMA)
DEFAULT_HEALTH_TIMEOUT_S = 3.0

# Identification reply schema for ``response_format: json_schema``. It mirrors
# the fields the identification prompt asks for, but only ``description`` is
# required and extra keys are allowed, and ``strict`` is false: the goal is a
# reply that always carries a description, not to reject optional fields a
# small model phrases differently. ArgusAI still parses and validates the
# reply itself afterwards.
IDENTIFICATION_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "description": {"type": "string"},
        "object_type": {
            "type": "string",
            "enum": ["person", "vehicle", "package", "animal", "unknown", "none"],
        },
        "count": {"type": ["integer", "null"]},
        "identity": {"type": "string"},
        "action": {"type": "string"},
        "direction": {"type": "string"},
        "package_or_carrier": {"type": "string"},
        "vehicle_make": {"type": "string"},
        "vehicle_model": {"type": "string"},
        "front_light_bar": {"type": "string"},
        "front_plate_present": {"type": "string"},
        "headlight_pattern": {"type": "string"},
        "drl_shape": {"type": "string"},
    },
    "required": ["description"],
    "additionalProperties": True,
}


def normalize_backend(value: Any) -> str:
    """``ollama`` or ``mlx``; anything unknown falls back to ``ollama``."""
    name = str(value or "").strip().lower()
    return name if name in LOCAL_VLM_BACKENDS else BACKEND_OLLAMA


def normalize_response_format(value: Any) -> str:
    name = str(value or "").strip().lower()
    return name if name in LOCAL_VLM_RESPONSE_FORMATS else FORMAT_JSON_OBJECT


def response_format_payload(fmt: str) -> Dict[str, Any]:
    """OpenAI ``response_format`` value for ``json_object`` or ``json_schema``."""
    if normalize_response_format(fmt) == FORMAT_JSON_SCHEMA:
        return {
            "type": FORMAT_JSON_SCHEMA,
            "json_schema": {
                "name": "argus_identification",
                "strict": False,
                "schema": copy.deepcopy(IDENTIFICATION_JSON_SCHEMA),
            },
        }
    return {"type": FORMAT_JSON_OBJECT}


def server_root(base_url: str) -> str:
    """Base URL without a trailing ``/`` or ``/v1`` (same rule as the bench scripts)."""
    parts = urlsplit((base_url or "").strip())
    path = parts.path.rstrip("/")
    path = path.removesuffix("/v1")
    return urlunsplit((parts.scheme, parts.netloc, path.rstrip("/"), "", ""))


def health_url(backend: str, base_url: str) -> str:
    """Readiness URL for the backend: Ollama ``/api/tags``, mlx-vlm ``/v1/models``."""
    root = server_root(base_url)
    return f"{root}/v1/models" if normalize_backend(backend) == BACKEND_MLX else f"{root}/api/tags"


def _listed_models(backend: str, data: Any) -> List[str]:
    if not isinstance(data, dict):
        return []
    if normalize_backend(backend) == BACKEND_MLX:
        items = data.get("data") or []
        return [str(m.get("id")) for m in items if isinstance(m, dict) and m.get("id")]
    items = data.get("models") or []
    names: List[str] = []
    for m in items:
        if isinstance(m, dict):
            for key in ("name", "model"):
                if m.get(key):
                    names.append(str(m[key]))
    return names


@dataclass(frozen=True)
class LocalVLMHealth:
    """Result of one readiness probe. ``detail`` never contains response bodies."""

    backend: str
    reachable: bool
    model_available: Optional[bool]
    status_code: Optional[int]
    detail: str

    @property
    def ok(self) -> bool:
        return self.reachable and self.model_available is not False


def _model_listed(model: str, listed: List[str]) -> bool:
    wanted = (model or "").strip()
    if not wanted:
        return False
    candidates = {wanted}
    if ":" not in wanted and "/" not in wanted:
        candidates.add(f"{wanted}:latest")
    for name in listed:
        if name in candidates or name.removesuffix(":latest") == wanted:
            return True
    return False


def check_local_vlm_health(
    base_url: str,
    model: str,
    backend: str = BACKEND_OLLAMA,
    timeout_s: float = DEFAULT_HEALTH_TIMEOUT_S,
) -> LocalVLMHealth:
    """Probe the local server's model list. Never raises.

    Ollama: ``GET /api/tags``. mlx-vlm: ``GET /v1/models``. Reachable means
    HTTP 200 with a JSON body. ``model_available`` is False only when the
    server listed models and the configured one is not among them.
    """
    import httpx

    backend = normalize_backend(backend)
    url = health_url(backend, base_url)
    try:
        # Local only: ignore proxy env vars so loopback traffic stays direct.
        with httpx.Client(timeout=timeout_s, trust_env=False, follow_redirects=False) as client:
            resp = client.get(url)
    except httpx.TimeoutException:
        return LocalVLMHealth(backend, False, None, None, f"{backend} server timed out")
    except httpx.HTTPError as exc:
        return LocalVLMHealth(backend, False, None, None, f"{backend} server unreachable ({type(exc).__name__})")
    if resp.status_code != 200:
        return LocalVLMHealth(backend, False, None, resp.status_code, f"{backend} health returned HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        return LocalVLMHealth(backend, False, None, resp.status_code, f"{backend} health returned non-JSON")
    listed = _listed_models(backend, data)
    if not listed:
        return LocalVLMHealth(backend, True, None, resp.status_code, f"{backend} server reachable; no models listed")
    available = _model_listed(model, listed)
    detail = f"{backend} server reachable" + ("" if available else "; configured model not listed")
    return LocalVLMHealth(backend, True, available, resp.status_code, detail)


def _rejects_response_format(exc: Exception) -> bool:
    """True for a 400/422 that names response_format or json_schema."""
    status = getattr(exc, "status_code", None)
    if status not in (400, 422):
        return False
    text = str(exc).lower()
    return "response_format" in text or "json_schema" in text or "schema" in text


def downscale_image_base64(image_base64: str, max_side: int) -> str:
    """Return a JPEG no larger than ``max_side`` on its long edge.

    Vision-token count (and so local latency and memory) grows with
    resolution. An image already within the limit is returned unchanged.
    """
    raw = base64.b64decode(image_base64)
    with Image.open(io.BytesIO(raw)) as img:
        if max(img.size) <= max_side:
            return image_base64
        ratio = max_side / float(max(img.size))
        size = (max(1, int(img.size[0] * ratio)), max(1, int(img.size[1] * ratio)))
        resized = img.convert("RGB").resize(size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    resized.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _reply_object(raw: str) -> Optional[dict]:
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def description_or_raise(raw: str, parsed_description: str) -> str:
    """The sentence to store, or ValueError when the reply has none.

    Small local models sometimes return the identification fields without a
    ``description`` (seen in ~half of empty-scene replies from a 4B model).
    The base parser would then store the raw JSON. An explicit empty frame
    gets the sentence the prompt asks for; any other reply without a
    description is a failure, so the placeholder stays.
    """
    data = _reply_object(raw)
    if data is None:
        return parsed_description  # plain-text reply
    text = data.get("description")
    if isinstance(text, str) and text.strip():
        return parsed_description
    if str(data.get("object_type") or "").strip().lower() == "none":
        return EMPTY_SCENE_DESCRIPTION
    raise ValueError("local model reply has no description")


class LocalVLMProvider(AIProviderBase):
    """Vision provider for a local OpenAI-compatible model server."""

    def __init__(
        self,
        base_url: str,
        model: str,
        max_image_side: int = 1024,
        default_timeout_s: float = DEFAULT_LOCAL_TIMEOUT_S,
        backend: str = BACKEND_OLLAMA,
        response_format: str = FORMAT_JSON_OBJECT,
    ):
        super().__init__(LOCAL_PROVIDER_API_KEY)
        self.base_url = base_url
        self.model = model
        self.max_image_side = max_image_side
        self.default_timeout_s = default_timeout_s
        self.backend = normalize_backend(backend)
        self.response_format = normalize_response_format(response_format)
        # Set once a server rejects json_schema; later calls use json_object.
        self._schema_unsupported = False
        # No SDK retries: a stopped local server should fail in milliseconds.
        self.client = build_openai_client(LOCAL_PROVIDER_API_KEY, base_url=base_url, max_retries=0)

    def _image_part(self, image_base64: str) -> dict:
        prepared = downscale_image_base64(image_base64, self.max_image_side)
        return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{prepared}"}}

    @property
    def effective_response_format(self) -> str:
        if self.response_format == FORMAT_JSON_SCHEMA and not self._schema_unsupported:
            return FORMAT_JSON_SCHEMA
        return FORMAT_JSON_OBJECT

    async def check_health(self, timeout_s: float = DEFAULT_HEALTH_TIMEOUT_S) -> LocalVLMHealth:
        import asyncio

        return await asyncio.to_thread(
            check_local_vlm_health, self.base_url, self.model, self.backend, timeout_s
        )

    async def _create(self, content: List[dict], timeout: float):
        async def call(fmt: str):
            return await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": self.system_prompt},
                    {"role": "user", "content": content},
                ],
                max_tokens=DESCRIPTION_MAX_OUTPUT_TOKENS,
                temperature=LOCAL_TEMPERATURE,
                response_format=response_format_payload(fmt),
                timeout=timeout,
            )

        fmt = self.effective_response_format
        try:
            return await call(fmt)
        except Exception as exc:
            if fmt != FORMAT_JSON_SCHEMA or not _rejects_response_format(exc):
                raise
            self._schema_unsupported = True
            logger.warning(
                "Local %s server rejected json_schema; using json_object from now on",
                self.backend,
                extra={"event_type": "local_vlm_json_schema_rejected", "backend": self.backend},
            )
            return await call(FORMAT_JSON_OBJECT)

    async def _complete(self, prompt: str, images_base64: List[str], request_timeout_s: Optional[float]) -> AIResult:
        start = time.time()
        try:
            content = [{"type": "text", "text": prompt}]
            content.extend(self._image_part(img) for img in images_base64)
            response = await self._create(
                content, resolve_request_timeout(request_timeout_s, self.default_timeout_s)
            )
            elapsed_ms = int((time.time() - start) * 1000)
            raw = (response.choices[0].message.content or "").strip()
            if not raw:
                raise ValueError("empty response from local model")
            description, ai_confidence, bounding_boxes = self._parse_confidence_response(raw)
            description = description_or_raise(raw, description)
            usage = response.usage
            return self._with_identification(
                AIResult(
                    description=description,
                    confidence=ai_confidence if ai_confidence is not None else 0,
                    objects_detected=self._extract_objects(description),
                    provider=LOCAL_PROVIDER_NAME,
                    tokens_used=usage.total_tokens if usage else 0,
                    response_time_ms=elapsed_ms,
                    cost_estimate=0.0,
                    success=True,
                    ai_confidence=ai_confidence,
                    bounding_boxes=bounding_boxes,
                ),
                raw,
            )
        except Exception as exc:  # noqa: BLE001 - provider contract: never raise
            return AIResult(
                description="",
                confidence=0,
                objects_detected=[],
                provider=LOCAL_PROVIDER_NAME,
                tokens_used=0,
                response_time_ms=int((time.time() - start) * 1000),
                cost_estimate=0.0,
                success=False,
                # Class plus message; the SDK message carries the status, not the body.
                error=f"{type(exc).__name__}: {str(exc)[:200]}",
            )

    async def generate_description(
        self,
        image_base64: str,
        camera_name: str,
        timestamp: str,
        detected_objects: List[str],
        custom_prompt: Optional[str] = None,
        audio_transcription: Optional[str] = None,
        ocr_result: Optional[OCRResult] = None,
        request_timeout_s: Optional[float] = None,
    ) -> AIResult:
        prompt = custom_prompt or self.user_prompt_template
        return await self._complete(prompt, [image_base64], request_timeout_s)

    async def generate_multi_image_description(
        self,
        images_base64: List[str],
        camera_name: str,
        timestamp: str,
        detected_objects: List[str],
        custom_prompt: Optional[str] = None,
        audio_transcription: Optional[str] = None,
        ocr_result: Optional[OCRResult] = None,
        request_timeout_s: Optional[float] = None,
    ) -> AIResult:
        prompt = custom_prompt or MULTI_FRAME_SYSTEM_PROMPT.format(num_frames=len(images_base64))
        return await self._complete(prompt, list(images_base64), request_timeout_s)
