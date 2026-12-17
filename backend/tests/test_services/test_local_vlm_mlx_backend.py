"""MLX local VLM backend and json_schema output (#691 Phase 3 PR5).

A local stub HTTP server stands in for Ollama's OpenAI-compatible endpoint and
for mlx_vlm.server, so no model daemon is needed. Covers backend selection,
request payloads (json_object, json_schema, multi-frame), the json_schema
fallback, response parsing, errors and timeouts, and readiness probes.
All addresses are loopback; images are synthetic.
"""
import base64
import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from app.core.config import Settings
from app.services.ai_providers.local_provider import (
    IDENTIFICATION_JSON_SCHEMA,
    LocalVLMProvider,
    check_local_vlm_health,
    health_url,
    response_format_payload,
    server_root,
)
from app.services.local_vlm_fallback import (
    LocalVLMConfig,
    LocalVLMFallbackService,
    RedescribeJob,
)
from PIL import Image

REPLY = json.dumps({
    "description": "A red car pulls into the driveway and stops near the garage.",
    "object_type": "vehicle",
    "count": 1,
    "vehicle_make": "cannot_tell",
    "confidence": 80,
})

_REQUIRED = {
    "ENCRYPTION_KEY": "YhLHon9m3QOhb394b-Qa761Vgj9ij3oLlT-moS2oRcg=",
    "JWT_SECRET_KEY": "test-secret-not-for-production",
}


def _jpeg_b64(w=640, h=360, color=(120, 30, 30)) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


class _Stub:
    """Configurable OpenAI-compatible stub. ``kind`` is ollama or mlx."""

    def __init__(self, kind="ollama"):
        self.kind = kind
        self.requests = []  # (path, parsed body)
        self.gets = []
        self.chat_status = 200
        self.chat_error = None
        self.reject_schema = False
        self.reply = REPLY
        self.delay = 0.0
        self.models = None
        self.health_status = 200
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                stub.gets.append(self.path)
                if stub.health_status != 200:
                    return self._send(stub.health_status, {"error": "nope"})
                if stub.kind == "ollama" and self.path == "/api/tags":
                    return self._send(200, stub.models if stub.models is not None else {
                        "models": [{"name": "qwen3-vl:4b-instruct", "model": "qwen3-vl:4b-instruct"}]})
                if stub.kind == "mlx" and self.path == "/v1/models":
                    return self._send(200, stub.models if stub.models is not None else {
                        "object": "list",
                        "data": [{"id": "mlx-community/Qwen3-VL-4B-Instruct-4bit", "object": "model"}]})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                stub.requests.append((self.path, body))
                if self.path != "/v1/chat/completions":
                    return self._send(404, {"error": "not found"})
                if stub.delay:
                    time.sleep(stub.delay)
                rf = body.get("response_format") or {}
                if stub.reject_schema and rf.get("type") == "json_schema":
                    return self._send(400, {"error": {
                        "message": "response_format type json_schema is not supported",
                        "type": "invalid_request_error"}})
                if stub.chat_status != 200:
                    return self._send(stub.chat_status, {"error": stub.chat_error or {"message": "bad"}})
                return self._send(200, {
                    "id": "chatcmpl-stub",
                    "object": "chat.completion",
                    "created": 0,
                    "model": body.get("model"),
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": stub.reply}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
                })

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def ollama_stub():
    s = _Stub("ollama")
    yield s
    s.close()


@pytest.fixture
def mlx_stub():
    s = _Stub("mlx")
    yield s
    s.close()


def _images_in(body):
    return [p for p in body["messages"][1]["content"] if p.get("type") == "image_url"]


# --- settings ---------------------------------------------------------------

def test_backend_defaults_to_ollama(monkeypatch):
    monkeypatch.delenv("LOCAL_VLM_BACKEND", raising=False)
    assert Settings(_env_file=None, **_REQUIRED).LOCAL_VLM_BACKEND == "ollama"


def test_backend_reads_mlx_from_env(monkeypatch):
    monkeypatch.setenv("LOCAL_VLM_BACKEND", "mlx")
    assert Settings(_env_file=None, **_REQUIRED).LOCAL_VLM_BACKEND == "mlx"


def test_backend_rejects_unknown_value():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(_env_file=None, LOCAL_VLM_BACKEND="lmstudio", **_REQUIRED)


def test_service_config_reads_backend_and_format(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "LOCAL_VLM_BACKEND", "mlx", raising=False)
    monkeypatch.setattr(settings, "LOCAL_VLM_RESPONSE_FORMAT", "json_schema", raising=False)
    cfg = LocalVLMConfig.from_settings()
    assert (cfg.backend, cfg.response_format) == ("mlx", "json_schema")


def test_default_config_keeps_ollama_and_json_object():
    cfg = LocalVLMConfig()
    assert (cfg.backend, cfg.response_format) == ("ollama", "json_object")


def test_unknown_backend_disables_fallback():
    cfg = LocalVLMConfig(enabled=True, backend="other")
    assert "LOCAL_VLM_BACKEND" in (cfg.problem() or "")


@pytest.mark.parametrize("backend,url,warn", [
    ("mlx", "http://127.0.0.1:11434/v1", True),
    ("ollama", "http://127.0.0.1:8081/v1", True),
    ("mlx", "http://127.0.0.1:8081/v1", False),
    ("ollama", "http://127.0.0.1:11434/v1", False),
])
def test_backend_url_mismatch_is_only_a_hint(backend, url, warn):
    cfg = LocalVLMConfig(enabled=True, backend=backend, base_url=url)
    assert (cfg.backend_url_mismatch() is not None) is warn
    assert cfg.problem() is None


def test_service_builds_provider_with_backend_and_format(mlx_stub):
    svc = LocalVLMFallbackService(config=LocalVLMConfig(
        enabled=True, base_url=mlx_stub.base_url, model="mlx-community/Qwen3-VL-4B-Instruct-4bit",
        backend="mlx", response_format="json_schema"))
    provider = svc._get_provider()
    assert provider.backend == "mlx"
    assert provider.response_format == "json_schema"


# --- payloads ---------------------------------------------------------------

def test_response_format_payloads():
    assert response_format_payload("json_object") == {"type": "json_object"}
    schema = response_format_payload("json_schema")
    assert schema["type"] == "json_schema"
    assert schema["json_schema"]["schema"]["required"] == ["description"]
    assert schema["json_schema"]["strict"] is False
    schema["json_schema"]["schema"]["required"].append("x")
    assert IDENTIFICATION_JSON_SCHEMA["required"] == ["description"]


@pytest.mark.asyncio
async def test_default_provider_request_is_unchanged(ollama_stub):
    provider = LocalVLMProvider(ollama_stub.base_url, "qwen3-vl:4b-instruct")
    result = await provider.generate_description(_jpeg_b64(), "Driveway", "t", [], custom_prompt="P")
    assert result.success, result.error
    path, body = ollama_stub.requests[0]
    assert path == "/v1/chat/completions"
    assert body["response_format"] == {"type": "json_object"}
    assert body["model"] == "qwen3-vl:4b-instruct"
    assert body["temperature"] == 0.2
    assert "keep_alive" not in body and "options" not in body and "format" not in body
    assert provider.backend == "ollama"


async def _check_payload(stub, fmt):
    model = "qwen3-vl:4b-instruct" if stub.kind == "ollama" else "mlx-community/Qwen3-VL-4B-Instruct-4bit"
    provider = LocalVLMProvider(stub.base_url, model, backend=stub.kind, response_format=fmt)
    result = await provider.generate_description(_jpeg_b64(), "Front Door", "t", [], custom_prompt="P")
    assert result.success, result.error
    assert result.provider == "local"
    assert "red car" in result.description
    assert result.identification["object_type"] == "vehicle"
    assert result.tokens_used == 140
    _, body = stub.requests[0]
    assert body["response_format"] == response_format_payload(fmt)
    assert body["messages"][1]["content"][0] == {"type": "text", "text": "P"}
    assert len(_images_in(body)) == 1
    assert _images_in(body)[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")


@pytest.mark.asyncio
async def test_ollama_payload_json_object(ollama_stub):
    await _check_payload(ollama_stub, "json_object")


@pytest.mark.asyncio
async def test_ollama_payload_json_schema(ollama_stub):
    await _check_payload(ollama_stub, "json_schema")


@pytest.mark.asyncio
async def test_mlx_payload_json_object(mlx_stub):
    await _check_payload(mlx_stub, "json_object")


@pytest.mark.asyncio
async def test_mlx_payload_json_schema(mlx_stub):
    await _check_payload(mlx_stub, "json_schema")


@pytest.mark.asyncio
async def test_multi_frame_payload_on_mlx_with_schema(mlx_stub):
    provider = LocalVLMProvider(mlx_stub.base_url, "mlx-community/Qwen3-VL-4B-Instruct-4bit",
                                backend="mlx", response_format="json_schema")
    frames = [_jpeg_b64(color=c) for c in ((10, 10, 10), (20, 200, 20), (30, 30, 200), (200, 200, 30))]
    result = await provider.generate_multi_image_description(frames, "Driveway", "t", [], custom_prompt="MULTI")
    assert result.success, result.error
    _, body = mlx_stub.requests[0]
    assert len(_images_in(body)) == 4
    assert body["response_format"]["type"] == "json_schema"
    assert body["messages"][0]["role"] == "system"


@pytest.mark.asyncio
async def test_service_multi_frame_job_reaches_mlx_stub(mlx_stub):
    svc = LocalVLMFallbackService(config=LocalVLMConfig(
        enabled=True, base_url=mlx_stub.base_url, model="mlx-community/Qwen3-VL-4B-Instruct-4bit",
        backend="mlx"))
    job = RedescribeJob("evt", _jpeg_b64(), None, "Driveway", "vehicle",
                        images_base64=[_jpeg_b64(), _jpeg_b64(color=(1, 2, 3)), _jpeg_b64(color=(4, 5, 6))])
    result = await svc.redescribe(job)
    assert result.success, result.error
    assert len(_images_in(mlx_stub.requests[0][1])) == 3


# --- json_schema fallback ---------------------------------------------------

@pytest.mark.asyncio
async def test_schema_rejection_retries_with_json_object_then_sticks(ollama_stub):
    ollama_stub.reject_schema = True
    provider = LocalVLMProvider(ollama_stub.base_url, "m", response_format="json_schema")
    first = await provider.generate_description(_jpeg_b64(), "c", "t", [])
    assert first.success, first.error
    formats = [b["response_format"]["type"] for _, b in ollama_stub.requests]
    assert formats == ["json_schema", "json_object"]
    second = await provider.generate_description(_jpeg_b64(), "c", "t", [])
    assert second.success
    formats = [b["response_format"]["type"] for _, b in ollama_stub.requests]
    assert formats == ["json_schema", "json_object", "json_object"]
    assert provider.effective_response_format == "json_object"


@pytest.mark.asyncio
async def test_other_400_errors_do_not_trigger_schema_fallback(mlx_stub):
    mlx_stub.chat_status = 400
    mlx_stub.chat_error = {"message": "model not found", "type": "invalid_request_error"}
    provider = LocalVLMProvider(mlx_stub.base_url, "missing", backend="mlx", response_format="json_schema")
    result = await provider.generate_description(_jpeg_b64(), "c", "t", [])
    assert result.success is False
    assert "400" in result.error
    assert len(mlx_stub.requests) == 1


# --- errors, timeouts, parsing ---------------------------------------------

@pytest.mark.asyncio
async def test_server_error_returns_failed_result(mlx_stub):
    mlx_stub.chat_status = 500
    provider = LocalVLMProvider(mlx_stub.base_url, "m", backend="mlx")
    result = await provider.generate_description(_jpeg_b64(), "c", "t", [])
    assert result.success is False and result.description == ""
    assert result.error.startswith("InternalServerError")


@pytest.mark.asyncio
async def test_timeout_returns_failed_result(mlx_stub):
    mlx_stub.delay = 2.0
    provider = LocalVLMProvider(mlx_stub.base_url, "m", backend="mlx")
    start = time.monotonic()
    result = await provider.generate_description(_jpeg_b64(), "c", "t", [], request_timeout_s=0.5)
    assert result.success is False
    assert "Timeout" in result.error
    assert time.monotonic() - start < 2.0


@pytest.mark.asyncio
async def test_empty_reply_is_a_failure(mlx_stub):
    mlx_stub.reply = ""
    provider = LocalVLMProvider(mlx_stub.base_url, "m", backend="mlx")
    result = await provider.generate_description(_jpeg_b64(), "c", "t", [])
    assert result.success is False


@pytest.mark.asyncio
async def test_fenced_json_reply_is_parsed(mlx_stub):
    mlx_stub.reply = "```json\n" + REPLY + "\n```"
    provider = LocalVLMProvider(mlx_stub.base_url, "m", backend="mlx", response_format="json_schema")
    result = await provider.generate_description(_jpeg_b64(), "c", "t", [])
    assert result.success, result.error
    assert result.identification["object_type"] == "vehicle"


@pytest.mark.asyncio
async def test_stopped_mlx_server_fails_fast():
    provider = LocalVLMProvider("http://127.0.0.1:9/v1", "m", backend="mlx")
    result = await provider.generate_description(_jpeg_b64(64, 64), "c", "t", [], request_timeout_s=5)
    assert result.success is False


# --- health -----------------------------------------------------------------

# --- health -----------------------------------------------------------------

@pytest.mark.parametrize("url,root", [
    ("http://127.0.0.1:8081/v1", "http://127.0.0.1:8081"),
    ("http://127.0.0.1:8081/v1/", "http://127.0.0.1:8081"),
    ("http://127.0.0.1:11434", "http://127.0.0.1:11434"),
])
def test_server_root(url, root):
    assert server_root(url) == root


def test_health_urls():
    assert health_url("ollama", "http://127.0.0.1:11434/v1") == "http://127.0.0.1:11434/api/tags"
    assert health_url("mlx", "http://127.0.0.1:8081/v1") == "http://127.0.0.1:8081/v1/models"
    assert health_url("mlx", "http://127.0.0.1:8081") == "http://127.0.0.1:8081/v1/models"


def test_ollama_health_uses_api_tags(ollama_stub):
    h = check_local_vlm_health(ollama_stub.base_url, "qwen3-vl:4b-instruct", "ollama")
    assert h.ok and h.reachable and h.model_available is True
    assert ollama_stub.gets == ["/api/tags"]


def test_mlx_health_uses_v1_models(mlx_stub):
    h = check_local_vlm_health(mlx_stub.base_url, "mlx-community/Qwen3-VL-4B-Instruct-4bit", "mlx")
    assert h.ok and h.model_available is True
    assert mlx_stub.gets == ["/v1/models"]


def test_health_reports_missing_model(mlx_stub):
    h = check_local_vlm_health(mlx_stub.base_url, "some/other-model", "mlx")
    assert h.reachable and h.model_available is False and not h.ok
    assert "not listed" in h.detail


def test_health_wrong_backend_endpoint_is_not_reachable(mlx_stub):
    # Asking an mlx server with the Ollama probe hits /api/tags, which is 404.
    h = check_local_vlm_health(mlx_stub.base_url, "m", "ollama")
    assert not h.reachable and h.status_code == 404


def test_health_server_error(ollama_stub):
    ollama_stub.health_status = 503
    h = check_local_vlm_health(ollama_stub.base_url, "m", "ollama")
    assert not h.reachable and h.status_code == 503


def test_health_unreachable_never_raises():
    h = check_local_vlm_health("http://127.0.0.1:9/v1", "m", "mlx", timeout_s=1)
    assert not h.reachable and not h.ok
    assert "unreachable" in h.detail


def test_health_no_models_listed_is_reachable(mlx_stub):
    mlx_stub.models = {"object": "list", "data": []}
    h = check_local_vlm_health(mlx_stub.base_url, "m", "mlx")
    assert h.reachable and h.model_available is None and h.ok


@pytest.mark.asyncio
async def test_provider_check_health(mlx_stub):
    provider = LocalVLMProvider(mlx_stub.base_url, "mlx-community/Qwen3-VL-4B-Instruct-4bit", backend="mlx")
    h = await provider.check_health()
    assert h.ok and h.backend == "mlx"


# --- launchd template -------------------------------------------------------

def test_launchd_template_is_loopback_single_model_and_placeholder_only():
    import plistlib
    from pathlib import Path

    path = Path(__file__).resolve().parents[2].parent / "deploy" / "launchd" / "com.argusai.mlx-vlm.plist"
    data = plistlib.loads(path.read_bytes())
    args = data["ProgramArguments"]
    assert args[args.index("--host") + 1] == "127.0.0.1"
    assert args[args.index("--port") + 1] == "8081"
    assert args.count("--model") == 1
    assert args[args.index("--model") + 1] == "mlx-community/Qwen3-VL-4B-Instruct-4bit"
    text = path.read_text()
    assert "__MLX_VLM_VENV__" in text and "__RUN_USER__" in text
    assert "/Users/" not in text and "/home/" not in text
    assert "16 GB" in text
