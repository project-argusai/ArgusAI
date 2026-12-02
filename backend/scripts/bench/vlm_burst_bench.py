"""(e) Burst load on the local VLM: N requests queued at once, served one at a
time (matching LOCAL_VLM concurrency 1). Reports queue wait, service time,
end-to-end latency, tokens, peak RSS of the serving process, swap delta.
Numbers only. Stops on unhealthy /health.

Backends:
  --backend ollama  (default) Ollama native /api/chat
  --backend openai  OpenAI-compatible /v1/chat/completions with `image_url`
                    data: URLs (mlx_vlm.server, vllm-mlx, LM Studio, ...)
--base-url may be given with or without a trailing /v1. --process-name picks
the process(es) whose RSS is sampled: matched case-insensitively against the
process name and its argv, e.g. `--process-name mlx_vlm` for `python -m
mlx_vlm.server`. --frames N sends N images per request (multi-frame).
"""
import argparse
import asyncio
import base64
import time
from pathlib import Path

import psutil

from common import (BACKENDS, RESPONSE_FORMATS, backend_healthy, chat, emit, normalize_base_url,
                    openai_base_url, process_rss_mb, resolve_response_format, summary, DESCRIPTION_SCHEMA)


PROMPT = {"system": None, "user": "Describe this security camera image in one sentence.", "num_predict": 300,
          "format": "none"}


def call(backend, base, model, imgs, fmt, timeout=300):
    """One request with `imgs` (list of base64 JPEGs). Returns chat() result."""
    return chat(backend, base, model, PROMPT["user"], imgs, timeout=timeout, system=PROMPT["system"],
                max_tokens=PROMPT["num_predict"], temperature=0.2, fmt=fmt, schema=DESCRIPTION_SCHEMA)


def pick_frames(b64s, i, frames):
    """`frames` consecutive images starting at i, wrapping around the pool."""
    return [b64s[(i * frames + k) % len(b64s)] for k in range(frames)]


async def main(a):
    from app.services.ai_providers.local_provider import downscale_image_base64
    base = normalize_base_url(a.base_url)
    fmt_default = "none"
    if a.prompt == "production":
        from vlm_blank_rate import build_prompt
        from app.services.ai_providers.local_provider import LocalVLMProvider
        from app.services.identification import DESCRIPTION_MAX_OUTPUT_TOKENS
        PROMPT.update(system=LocalVLMProvider(base_url=openai_base_url(base), model=a.model).system_prompt,
                      user=build_prompt(), num_predict=DESCRIPTION_MAX_OUTPUT_TOKENS)
        fmt_default = "json_object"
    fmt = resolve_response_format(a.backend, a.response_format, fmt_default)
    imgs = sorted(Path(a.images).glob("*.jpg"))
    if not imgs:
        raise SystemExit("no .jpg images found in --images")
    b64s = [downscale_image_base64(base64.b64encode(p.read_bytes()).decode(), a.max_side) for p in imgs]
    await asyncio.to_thread(call, a.backend, base, a.model, pick_frames(b64s, 0, a.frames), fmt)  # warm
    swap0 = psutil.swap_memory().used
    peak = {"rss": 0.0, "sys_used_pct": 0.0}
    stop = False

    async def sampler():
        while not stop:
            peak["rss"] = max(peak["rss"], process_rss_mb(a.process_name))
            peak["sys_used_pct"] = max(peak["sys_used_pct"], psutil.virtual_memory().percent)
            await asyncio.sleep(1)

    s = asyncio.create_task(sampler())
    t0 = time.perf_counter()
    q = asyncio.Queue()
    for i in range(a.burst):
        q.put_nowait((i, t0))
    waits, svc, e2e, aborted = [], [], [], False
    errors, ptoks, ctoks, truncated = {}, 0, 0, 0
    while not q.empty():
        if not backend_healthy():
            aborted = True
            break
        i, enq = await q.get()
        st = time.perf_counter()
        try:
            r = await asyncio.to_thread(call, a.backend, base, a.model, pick_frames(b64s, i, a.frames), fmt)
        except Exception as e:  # noqa: BLE001 - count by class name only, never the message
            errors[type(e).__name__] = errors.get(type(e).__name__, 0) + 1
            continue
        en = time.perf_counter()
        waits.append(st - enq); svc.append(en - st); e2e.append(en - enq)
        ptoks += r["prompt_tokens"] or 0
        ctoks += r["completion_tokens"] or 0
        truncated += r["finish_reason"] in ("length", "max_tokens")
    stop = True
    await s
    emit("vlm_burst", {"backend": a.backend, "model": a.model, "prompt": a.prompt, "response_format": fmt,
                       "frames": a.frames, "max_side": a.max_side, "process_name": a.process_name,
                       "burst": a.burst, "completed": len(svc), "errors": errors,
                       "aborted_unhealthy": aborted,
                       "queue_wait_s": summary(waits), "service_s": summary(svc), "end_to_end_s": summary(e2e),
                       "drain_s": round(time.perf_counter() - t0, 1),
                       "throughput_per_min": round(60 * len(svc) / max(1e-6, sum(svc)), 2),
                       "prompt_tokens_total": ptoks, "completion_tokens_total": ctoks,
                       "completion_tokens_per_s": round(ctoks / max(1e-6, sum(svc)), 1),
                       "truncated": truncated,
                       "process_rss_peak_mb": round(peak["rss"]),
                       "system_mem_peak_pct": peak["sys_used_pct"],
                       "swap_delta_mb": round((psutil.swap_memory().used - swap0) / 1e6)})


def build_parser():
    p = argparse.ArgumentParser()
    p.add_argument("--images", required=True)
    p.add_argument("--burst", type=int, default=10)
    p.add_argument("--prompt", choices=["short", "production"], default="production")
    p.add_argument("--model", default="qwen3-vl:4b-instruct")
    p.add_argument("--backend", choices=BACKENDS, default="ollama",
                   help="ollama: /api/chat; openai: /v1/chat/completions (mlx_vlm.server etc.)")
    p.add_argument("--base-url", "--ollama", dest="base_url", default="http://127.0.0.1:11434",
                   help="server root; a trailing /v1 is accepted and normalized (--ollama is a legacy alias)")
    p.add_argument("--process-name", default="ollama",
                   help="substring matched against process name/argv for RSS sampling (e.g. mlx_vlm)")
    p.add_argument("--frames", type=int, default=1, help="images per request (multi-frame when > 1)")
    p.add_argument("--max-side", type=int, default=1024, help="downscale each image so its long side is <= this")
    p.add_argument("--response-format", choices=RESPONSE_FORMATS, default="auto",
                   help="auto: json_object for --prompt production, none for short")
    return p


if __name__ == "__main__":
    args = build_parser().parse_args()
    if args.frames < 1:
        raise SystemExit("--frames must be >= 1")
    if args.max_side < 64:
        raise SystemExit("--max-side must be >= 64")
    asyncio.run(main(args))
