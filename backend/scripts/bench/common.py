"""Shared helpers for the Phase 0 benchmarks. Read-only against prod."""
from __future__ import annotations

import json
import os
import re
import statistics
import sys
import time
import urllib.request
from pathlib import Path

BACKEND = Path(os.environ.get("ARGUS_BACKEND") or Path(__file__).resolve().parents[2])
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

BENCH_DIR = Path(os.environ.get("BENCH_DIR", "/tmp/argus-bench"))
HEALTH_URL = os.environ.get("ARGUS_HEALTH_URL", "http://127.0.0.1:8000/health")


def bench_dir(sub: str = "") -> Path:
    p = BENCH_DIR / sub if sub else BENCH_DIR
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def backend_healthy(timeout: float = 5.0, attempts: int = 2, retry_delay: float = 1.0) -> bool:
    """True when /health reports `healthy`. A single slow or failed probe is
    retried (up to `attempts` in total) so one blip does not abort a long run."""
    for i in range(max(1, attempts)):
        try:
            with urllib.request.urlopen(HEALTH_URL, timeout=timeout) as r:
                if json.loads(r.read()).get("status") == "healthy":
                    return True
        except Exception:
            pass
        if i + 1 < attempts:
            time.sleep(retry_delay)
    return False


def require_healthy() -> None:
    if not backend_healthy():
        print(json.dumps({"abort": "backend /health not healthy"}))
        sys.exit(3)


def readonly_session():
    """SQLAlchemy session on the prod SQLite DB opened with mode=ro."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.core.config import settings

    url = settings.DATABASE_URL
    if not url.startswith("sqlite:///"):
        raise SystemExit("only SQLite is supported by this harness")
    path = Path(url[len("sqlite:///"):])
    if not path.is_absolute():
        path = (BACKEND / path).resolve()
    eng = create_engine(f"sqlite:///file:{path}?mode=ro&uri=true", connect_args={"uri": True})
    return sessionmaker(bind=eng)()


async def protect_client():
    """A fresh uiprotect client for the first configured controller (read-only use)."""
    from uiprotect import ProtectApiClient
    from app.models.protect_controller import ProtectController

    db = readonly_session()
    try:
        c = db.query(ProtectController).first()
        if c is None:
            raise SystemExit("no Protect controller configured")
        client = ProtectApiClient(
            host=c.host, port=c.port, username=c.username,
            password=c.get_decrypted_password(), verify_ssl=c.verify_ssl,
        )
    finally:
        db.close()
    await client.update()
    return client


def summary(values):
    v = sorted(values)
    if not v:
        return {"n": 0}
    def pct(p):
        return round(v[min(len(v) - 1, int(round(p * (len(v) - 1))))], 1)
    return {"n": len(v), "min": round(v[0], 1), "p50": pct(0.5), "p95": pct(0.95),
            "max": round(v[-1], 1), "mean": round(statistics.fmean(v), 1)}


def emit(name: str, data: dict) -> None:
    data = {"bench": name, "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **data}
    print(json.dumps(data, indent=1))
    with open(bench_dir() / f"{name}.json", "w") as f:
        json.dump(data, f, indent=1)


def rtsps_urls(client, channel: str):
    """{cam_index: (protect_camera_id, url, 'WxH')} for the named channel (High/Medium/Low).
    URLs carry a secret token: never print or log them."""
    out = {}
    cams = [c for c in client.bootstrap.cameras.values() if c.is_connected]
    for i, cam in enumerate(cams):
        for ch in cam.channels:
            if ch.name.lower() == channel.lower() and ch.is_rtsp_enabled:
                out[i] = (cam.id, ch.rtsps_url, f"{ch.width}x{ch.height}")
    return out


def grab_frame(url: str, timeout: float = 10.0):
    """Open an RTSPS stream, return (PIL.Image, seconds) for the first decoded frame."""
    import av
    t = time.perf_counter()
    c = av.open(url, options={"rtsp_transport": "tcp"}, timeout=timeout)
    try:
        for frame in c.decode(video=0):
            img = frame.to_image()
            return img, time.perf_counter() - t
    finally:
        c.close()
    raise RuntimeError("no frame")


# ---------------------------------------------------------------------------
# VLM HTTP helpers shared by vlm_blank_rate.py and vlm_burst_bench.py.
# Two wire formats: Ollama native (/api/chat) and OpenAI-compatible
# (/v1/chat/completions, e.g. mlx_vlm.server, vllm-mlx, LM Studio).
# Pure functions: they build payloads and parse replies; nothing here logs
# images, descriptions or URLs.
# ---------------------------------------------------------------------------

BACKENDS = ("ollama", "openai")
RESPONSE_FORMATS = ("auto", "none", "json_object", "json_schema")

DESCRIPTION_SCHEMA = {
    "type": "object",
    "properties": {
        "description": {"type": "string", "minLength": 1},
        "object_type": {"type": "string", "enum": ["person", "vehicle", "animal", "package", "none", "other"]},
        "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
    },
    "required": ["description", "object_type", "confidence"],
}


def normalize_base_url(url: str) -> str:
    """Server root without a trailing slash or a trailing /v1.

    `http://host:8080`, `http://host:8080/` and `http://host:8080/v1/` all
    become `http://host:8080`, so callers can append `/v1/chat/completions`
    or `/api/chat` without ever producing `/v1/v1`.
    """
    u = (url or "").strip().rstrip("/")
    if u.endswith("/v1"):
        u = u[: -len("/v1")].rstrip("/")
    return u


def openai_base_url(url: str) -> str:
    """Normalized root + /v1 (the form LocalVLMProvider expects)."""
    return f"{normalize_base_url(url)}/v1"


def chat_url(backend: str, base_url: str) -> str:
    _check_backend(backend)
    root = normalize_base_url(base_url)
    return f"{root}/v1/chat/completions" if backend == "openai" else f"{root}/api/chat"


def _check_backend(backend: str) -> None:
    if backend not in BACKENDS:
        raise ValueError(f"unknown backend {backend!r}; expected one of {BACKENDS}")


def resolve_response_format(backend: str, requested: str, default: str) -> str:
    """'auto' -> `default`; anything else must be a known format."""
    if requested not in RESPONSE_FORMATS:
        raise ValueError(f"unknown response format {requested!r}; expected one of {RESPONSE_FORMATS}")
    return default if requested == "auto" else requested


def openai_response_format(fmt: str, schema: dict | None = None):
    """OpenAI `response_format` value for fmt (none/json_object/json_schema)."""
    if fmt == "none":
        return None
    if fmt == "json_object":
        return {"type": "json_object"}
    if fmt == "json_schema":
        return {"type": "json_schema",
                "json_schema": {"name": "description", "strict": True, "schema": schema or DESCRIPTION_SCHEMA}}
    raise ValueError(f"unknown response format {fmt!r}")


def ollama_format(fmt: str, schema: dict | None = None):
    """Ollama `format` value for fmt (none/json_object/json_schema)."""
    if fmt == "none":
        return None
    if fmt == "json_object":
        return "json"
    if fmt == "json_schema":
        return schema or DESCRIPTION_SCHEMA
    raise ValueError(f"unknown response format {fmt!r}")


def build_chat_request(backend: str, base_url: str, model: str, prompt: str, images_b64,
                       system: str | None = None, max_tokens: int = 300, temperature: float = 0.2,
                       fmt: str = "none", schema: dict | None = None, keep_alive: str = "10m"):
    """(url, body) for one chat call with one or more base64 JPEG images.

    `images_b64` are raw base64 strings (no data: prefix). Ollama takes them in
    the message's `images` list; OpenAI-compatible servers take
    `image_url` content parts with `data:image/jpeg;base64,...` URLs.
    """
    _check_backend(backend)
    images_b64 = list(images_b64)
    url = chat_url(backend, base_url)
    if backend == "openai":
        content = [{"type": "text", "text": prompt}]
        content += [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in images_b64]
        msgs = [{"role": "user", "content": content}]
        if system:
            msgs.insert(0, {"role": "system", "content": system})
        body = {"model": model, "stream": False, "messages": msgs,
                "max_tokens": max_tokens, "temperature": temperature}
        rf = openai_response_format(fmt, schema)
        if rf:
            body["response_format"] = rf
        return url, body
    msgs = [{"role": "user", "content": prompt, "images": images_b64}]
    if system:
        msgs.insert(0, {"role": "system", "content": system})
    body = {"model": model, "stream": False, "keep_alive": keep_alive, "messages": msgs,
            "options": {"num_predict": max_tokens, "temperature": temperature}}
    f = ollama_format(fmt, schema)
    if f:
        body["format"] = f
    return url, body


def _content_text(content) -> str:
    """OpenAI message content is a string or a list of {type: text, text} parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content
                       if isinstance(part, dict) and part.get("type", "text") == "text")
    return ""


def parse_chat_response(backend: str, data: dict) -> dict:
    """Normalize a reply to {text, prompt_tokens, completion_tokens, finish_reason}.

    Token counts are None when the server did not report them. Raises
    ValueError on an error payload or an OpenAI reply without choices.
    """
    _check_backend(backend)
    if not isinstance(data, dict):
        raise ValueError("response is not a JSON object")
    if data.get("error"):
        err = data["error"]
        kind = err.get("type") or err.get("code") if isinstance(err, dict) else None
        raise ValueError(f"server error: {kind or 'unknown'}")
    if backend == "openai":
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("no choices in response")
        ch = choices[0] or {}
        usage = data.get("usage") or {}
        return {"text": _content_text((ch.get("message") or {}).get("content")),
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "finish_reason": ch.get("finish_reason")}
    return {"text": (data.get("message") or {}).get("content") or "",
            "prompt_tokens": data.get("prompt_eval_count"),
            "completion_tokens": data.get("eval_count"),
            "finish_reason": data.get("done_reason")}


def post_json(url: str, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def chat(backend: str, base_url: str, model: str, prompt: str, images_b64, timeout: float = 300, **kw) -> dict:
    """One blocking chat call; returns parse_chat_response() output."""
    url, body = build_chat_request(backend, base_url, model, prompt, images_b64, **kw)
    return parse_chat_response(backend, post_json(url, body, timeout))


_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)


def parse_json_text(text: str):
    """json.loads that tolerates a ```json fenced reply; '' -> None."""
    t = (text or "").strip()
    if not t:
        return None
    m = _FENCE.match(t)
    return json.loads(m.group(1) if m else t)


# --- process memory --------------------------------------------------------

def process_matches(needle: str, name: str | None, cmdline) -> bool:
    """True if `needle` (case-insensitive) is in the process name or any argv token.

    argv is checked because `mlx_vlm.server` runs as `python -m mlx_vlm.server`,
    so its process name is just `python`.
    """
    n = (needle or "").strip().lower()
    if not n:
        return False
    if n in (name or "").lower():
        return True
    return any(n in str(tok).lower() for tok in (cmdline or []))


def process_rss_mb(needle: str) -> float:
    """Summed RSS (MB) of processes matching `needle`, excluding this process
    and its ancestors (so the shell that launched the bench with the needle in
    its own argv is not counted)."""
    import psutil

    me = psutil.Process()
    skip = {me.pid}
    try:
        skip.update(p.pid for p in me.parents())
    except psutil.Error:
        pass
    tot = 0
    for p in psutil.process_iter(["pid", "name", "cmdline", "memory_info"]):
        info = p.info
        if info["pid"] in skip or info.get("memory_info") is None:
            continue
        if process_matches(needle, info.get("name"), info.get("cmdline")):
            tot += info["memory_info"].rss
    return tot / 1e6
