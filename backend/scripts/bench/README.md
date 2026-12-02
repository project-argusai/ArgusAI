# Local-first Phase 0 benchmarks

Read-only benchmarks for the local-first plan (see the linked issue). They never
write to the ArgusAI database, `.env`, or daemons, and they print numbers only:
no images, descriptions, camera names, IDs, or URLs.

Run from `backend/` with the backend venv. Put scratch output in a temp dir
outside the repo (`BENCH_DIR`, default `/tmp/argus-bench`) and delete it after.

| Script | Benchmark |
|---|---|
| `common.py` | read-only DB access, Protect client, `/health` guard, stats helpers |
| `protect_snapshot_bench.py` | (b) full-res snapshot latency/reliability, plus RTSP channel inventory (no URLs) |
| `vlm_blank_rate.py` | (a) blank-description rate: current prompt path vs JSON-schema structured output (`--backend ollama` `format`, or `--backend openai` `response_format`) |
| `detector_coreml_bench.py` | (c) RF-DETR vs YOLOX (Apache-2.0) on CoreML: latency, memory |
| `substream_decode_bench.py` | (d) N x low-res RTSPS decode at full rate, keep 1-2 fps: CPU, RSS, network |
| `vlm_burst_bench.py` | (e) burst of N queued VLM requests (`--prompt production` default): queue wait, p50/p95, tokens, serving-process RSS, swap. `--backend ollama\|openai`, `--process-name`, `--frames` (see below) |
| `frame_grab_bench.py` | on-demand full-res frame grab from High/Medium RTSPS: latency, resolution, CPU, RSS |
| `event_frame_collector.py`, `collector_ctl.sh` | collects High-stream frames + thumbnails for real person/vehicle events into `~/argus-bench-frames` (700, never leaves the host), capped at 300 events / 2 GB |

Every long-running script polls `http://127.0.0.1:8000/health` and stops if it
is not `healthy`.

## Benchmarking an OpenAI-compatible server (e.g. MLX)

`vlm_burst_bench.py` and `vlm_blank_rate.py` take `--backend ollama|openai`
(default `ollama`, unchanged). With `--backend openai` they POST
`{base}/v1/chat/completions` with `image_url` parts (`data:image/jpeg;base64,...`),
`max_tokens`, and an optional `response_format` (`json_object`, `json_schema`, or
none). `--base-url` is the server root; a trailing `/v1` is accepted and never
doubled (`--ollama` still works as an alias).

```bash
# separate venv, spare port, loopback only; never the prod daemon or .env
python -m mlx_vlm.server --model mlx-community/Qwen3-VL-4B-Instruct-4bit --port 8081 --host 127.0.0.1

PYTHONPATH=. python scripts/bench/vlm_burst_bench.py --images "$FRAMES" --burst 10 \
  --backend openai --base-url http://127.0.0.1:8081 \
  --model mlx-community/Qwen3-VL-4B-Instruct-4bit --process-name mlx_vlm --frames 1
```

`--process-name` is matched (case-insensitively) against each process's name and
argv, so `mlx_vlm` finds `python -m mlx_vlm.server`. The default `ollama` keeps
the old behaviour. The benchmark itself and its parent shells are excluded.
Output adds `backend`, `response_format`, token totals, tokens/s, `truncated`
(finish_reason `length`), per-class `errors`, and `process_rss_peak_mb`.
