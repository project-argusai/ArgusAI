"""Bench harness: OpenAI-compatible backend switch and process-name RSS matching.

All fixtures are synthetic and all HTTP is mocked; nothing here touches a real
model server, the ArgusAI database, or a camera.
"""
import asyncio
import importlib
import io
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

BENCH = Path(__file__).resolve().parents[2] / "scripts" / "bench"


@pytest.fixture(scope="module")
def bench():
    """Import the bench scripts (they use flat `from common import ...`)."""
    sys.path.insert(0, str(BENCH))
    try:
        for name in ("common", "vlm_blank_rate", "vlm_burst_bench"):
            sys.modules.pop(name, None)
        mods = {n: importlib.import_module(n) for n in ("common", "vlm_blank_rate", "vlm_burst_bench")}
        yield type("Bench", (), mods)
    finally:
        sys.path.remove(str(BENCH))
        for name in ("common", "vlm_blank_rate", "vlm_burst_bench"):
            sys.modules.pop(name, None)


def _jpeg(tmp_path, name, color):
    p = tmp_path / name
    Image.new("RGB", (64, 48), color).save(p, "JPEG")
    return p


def _openai_reply(text, prompt=11, completion=7, finish="stop"):
    return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": finish}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion}}


def _ollama_reply(text, prompt=11, completion=7):
    return {"message": {"role": "assistant", "content": text}, "done_reason": "stop",
            "prompt_eval_count": prompt, "eval_count": completion}


class _FakeResp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestBaseUrl:
    @pytest.mark.parametrize("raw", [
        "http://mlx.test:8080", "http://mlx.test:8080/", "http://mlx.test:8080/v1", "http://mlx.test:8080/v1/",
        "  http://mlx.test:8080/v1  ",
    ])
    def test_normalized_root_has_no_v1(self, bench, raw):
        assert bench.common.normalize_base_url(raw) == "http://mlx.test:8080"

    @pytest.mark.parametrize("raw", ["http://mlx.test:8080", "http://mlx.test:8080/v1", "http://mlx.test:8080/v1/"])
    def test_openai_chat_url_never_doubles_v1(self, bench, raw):
        url = bench.common.chat_url("openai", raw)
        assert url == "http://mlx.test:8080/v1/chat/completions"
        assert "/v1/v1" not in url

    @pytest.mark.parametrize("raw", ["http://ollama.test:11434", "http://ollama.test:11434/v1"])
    def test_ollama_chat_url(self, bench, raw):
        assert bench.common.chat_url("ollama", raw) == "http://ollama.test:11434/api/chat"

    def test_openai_base_url_for_provider(self, bench):
        assert bench.common.openai_base_url("http://x.test:1/v1/") == "http://x.test:1/v1"

    def test_unknown_backend_rejected(self, bench):
        with pytest.raises(ValueError):
            bench.common.chat_url("vllm", "http://x.test")


class TestRequestPayloads:
    def test_ollama_single_image(self, bench):
        url, body = bench.common.build_chat_request("ollama", "http://o.test", "m", "describe", ["AAA"], system="sys",
                                                    max_tokens=50, fmt="none")
        assert url == "http://o.test/api/chat"
        assert body["messages"][0] == {"role": "system", "content": "sys"}
        assert body["messages"][1] == {"role": "user", "content": "describe", "images": ["AAA"]}
        assert body["options"] == {"num_predict": 50, "temperature": 0.2}
        assert body["stream"] is False and "format" not in body and "response_format" not in body

    def test_ollama_formats(self, bench):
        c = bench.common
        _, b = c.build_chat_request("ollama", "http://o.test", "m", "p", ["A"], fmt="json_object")
        assert b["format"] == "json"
        _, b = c.build_chat_request("ollama", "http://o.test", "m", "p", ["A"], fmt="json_schema")
        assert b["format"] == c.DESCRIPTION_SCHEMA

    def test_openai_single_image_uses_data_url_part(self, bench):
        url, body = bench.common.build_chat_request("openai", "http://m.test:8080/v1", "mlx-community/some-model",
                                                    "describe", ["QUJD"], system="sys", max_tokens=64)
        assert url == "http://m.test:8080/v1/chat/completions"
        assert body["model"] == "mlx-community/some-model"
        assert body["max_tokens"] == 64 and body["stream"] is False
        assert "options" not in body and "keep_alive" not in body and "format" not in body
        sys_msg, user = body["messages"]
        assert sys_msg == {"role": "system", "content": "sys"}
        assert user["role"] == "user"
        assert user["content"] == [
            {"type": "text", "text": "describe"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}},
        ]
        assert "response_format" not in body

    def test_openai_multi_image_preserves_order(self, bench):
        _, body = bench.common.build_chat_request("openai", "http://m.test", "m", "p", ["A1", "B2", "C3"])
        parts = body["messages"][0]["content"]
        assert [p["type"] for p in parts] == ["text", "image_url", "image_url", "image_url"]
        assert [p["image_url"]["url"] for p in parts[1:]] == [f"data:image/jpeg;base64,{x}" for x in ("A1", "B2", "C3")]

    def test_openai_ollama_multi_image(self, bench):
        _, body = bench.common.build_chat_request("ollama", "http://o.test", "m", "p", ["A1", "B2"])
        assert body["messages"][0]["images"] == ["A1", "B2"]

    def test_openai_json_object(self, bench):
        _, body = bench.common.build_chat_request("openai", "http://m.test", "m", "p", ["A"], fmt="json_object")
        assert body["response_format"] == {"type": "json_object"}

    def test_openai_json_schema(self, bench):
        _, body = bench.common.build_chat_request("openai", "http://m.test", "m", "p", ["A"], fmt="json_schema")
        rf = body["response_format"]
        assert rf["type"] == "json_schema"
        assert rf["json_schema"]["schema"] == bench.common.DESCRIPTION_SCHEMA
        assert rf["json_schema"]["name"] and rf["json_schema"]["strict"] is True

    def test_openai_none_has_no_response_format(self, bench):
        _, body = bench.common.build_chat_request("openai", "http://m.test", "m", "p", ["A"], fmt="none")
        assert "response_format" not in body

    def test_payload_is_json_serializable(self, bench):
        for backend in bench.common.BACKENDS:
            _, body = bench.common.build_chat_request(backend, "http://x.test", "m", "p", ["A"], fmt="json_schema")
            json.dumps(body)

    def test_response_format_auto_uses_default(self, bench):
        c = bench.common
        assert c.resolve_response_format("openai", "auto", "json_object") == "json_object"
        assert c.resolve_response_format("openai", "none", "json_object") == "none"
        with pytest.raises(ValueError):
            c.resolve_response_format("openai", "yaml", "none")


class TestResponseParsing:
    def test_openai_string_content_and_usage(self, bench):
        r = bench.common.parse_chat_response("openai", _openai_reply('{"a": 1}', 120, 33, "length"))
        assert r == {"text": '{"a": 1}', "prompt_tokens": 120, "completion_tokens": 33, "finish_reason": "length"}

    def test_openai_content_parts(self, bench):
        data = {"choices": [{"message": {"content": [{"type": "text", "text": "ab"}, {"type": "text", "text": "cd"}]}}]}
        r = bench.common.parse_chat_response("openai", data)
        assert r["text"] == "abcd" and r["prompt_tokens"] is None and r["completion_tokens"] is None

    def test_openai_null_content_is_empty(self, bench):
        assert bench.common.parse_chat_response("openai", {"choices": [{"message": {"content": None}}]})["text"] == ""

    def test_openai_no_choices_raises(self, bench):
        with pytest.raises(ValueError):
            bench.common.parse_chat_response("openai", {"choices": []})

    def test_error_payload_raises_without_message(self, bench):
        with pytest.raises(ValueError) as ei:
            bench.common.parse_chat_response("openai", {"error": {"type": "invalid_request", "message": "SECRET detail"}})
        assert "SECRET" not in str(ei.value) and "invalid_request" in str(ei.value)

    def test_ollama_reply(self, bench):
        r = bench.common.parse_chat_response("ollama", _ollama_reply("hi", 5, 2))
        assert r == {"text": "hi", "prompt_tokens": 5, "completion_tokens": 2, "finish_reason": "stop"}

    def test_parse_json_text(self, bench):
        p = bench.common.parse_json_text
        assert p('{"a": 1}') == {"a": 1}
        assert p('```json\n{"a": 1}\n```') == {"a": 1}
        assert p("   ") is None
        with pytest.raises(json.JSONDecodeError):
            p("not json")


class TestChatMockedHttp:
    def test_chat_hits_openai_url_with_payload(self, bench):
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["body"] = json.loads(req.data)
            seen["timeout"] = timeout
            return _FakeResp(_openai_reply("ok"))

        with patch("urllib.request.urlopen", fake_urlopen):
            r = bench.common.chat("openai", "http://m.test:8080/v1", "mdl", "p", ["A", "B"], timeout=12,
                                  fmt="json_object")
        assert seen["url"] == "http://m.test:8080/v1/chat/completions"
        assert seen["timeout"] == 12
        assert len(seen["body"]["messages"][0]["content"]) == 3
        assert seen["body"]["response_format"] == {"type": "json_object"}
        assert r["text"] == "ok"

    def test_chat_hits_ollama_url(self, bench):
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            return _FakeResp(_ollama_reply("ok"))

        with patch("urllib.request.urlopen", fake_urlopen):
            bench.common.chat("ollama", "http://o.test:11434/v1/", "m", "p", ["A"])
        assert seen["url"] == "http://o.test:11434/api/chat"


class TestProcessRss:
    def test_matches_name_case_insensitive(self, bench):
        m = bench.common.process_matches
        assert m("ollama", "Ollama", [])
        assert m("OLLAMA", "ollama-runner", None)
        assert not m("ollama", "python3", ["python3", "-m", "other"])

    def test_matches_argv_for_python_module_servers(self, bench):
        m = bench.common.process_matches
        assert m("mlx_vlm", "python3.12", ["/venv/bin/python3.12", "-m", "mlx_vlm.server", "--port", "8081"])
        assert m("mlx_vlm", "Python", ["python", "-m", "MLX_VLM.server"])

    def test_empty_needle_matches_nothing(self, bench):
        assert not bench.common.process_matches("", "python", ["python"])
        assert not bench.common.process_matches("  ", "python", ["python"])

    def _proc(self, pid, name, cmdline, rss):
        p = MagicMock()
        p.info = {"pid": pid, "name": name, "cmdline": cmdline, "memory_info": MagicMock(rss=rss)}
        return p

    def test_rss_sums_matches_and_skips_self_and_parents(self, bench):
        import psutil

        procs = [
            self._proc(100, "python3", ["python3", "-m", "mlx_vlm.server"], 3_000_000_000),
            self._proc(101, "python3", ["python3", "-m", "mlx_vlm.server", "--worker"], 500_000_000),
            self._proc(200, "bash", ["bash", "-c", "bench.py --process-name mlx_vlm"], 9_000_000),  # parent shell
            self._proc(300, "python3", ["python3", "vlm_burst_bench.py", "--process-name", "mlx_vlm"], 80_000_000),  # self
            self._proc(400, "ollama", ["ollama", "serve"], 7_000_000_000),
        ]
        me = MagicMock(pid=300)
        me.parents.return_value = [MagicMock(pid=200)]
        with patch.object(psutil, "Process", return_value=me), patch.object(psutil, "process_iter", return_value=procs):
            assert bench.common.process_rss_mb("mlx_vlm") == pytest.approx(3500.0)
            assert bench.common.process_rss_mb("ollama") == pytest.approx(7000.0)
            assert bench.common.process_rss_mb("nothing-matches") == 0

    def test_rss_ignores_processes_without_memory_info(self, bench):
        import psutil

        p = self._proc(1, "ollama", ["ollama"], 1)
        p.info["memory_info"] = None
        me = MagicMock(pid=2)
        me.parents.return_value = []
        with patch.object(psutil, "Process", return_value=me), patch.object(psutil, "process_iter", return_value=[p]):
            assert bench.common.process_rss_mb("ollama") == 0


class TestCli:
    def test_burst_defaults_unchanged(self, bench):
        a = bench.vlm_burst_bench.build_parser().parse_args(["--images", "x"])
        assert (a.backend, a.process_name, a.frames, a.response_format) == ("ollama", "ollama", 1, "auto")
        assert a.max_side == 1024
        assert a.base_url == "http://127.0.0.1:11434"

    def test_burst_flags(self, bench):
        a = bench.vlm_burst_bench.build_parser().parse_args(
            ["--images", "x", "--backend", "openai", "--base-url", "http://127.0.0.1:8081/v1",
             "--process-name", "mlx_vlm", "--frames", "4", "--response-format", "json_schema", "--max-side", "512"])
        assert (a.backend, a.process_name, a.frames, a.response_format) == ("openai", "mlx_vlm", 4, "json_schema")
        assert a.max_side == 512

    def test_legacy_ollama_flag_is_alias(self, bench):
        a = bench.vlm_burst_bench.build_parser().parse_args(["--images", "x", "--ollama", "http://h.test:1"])
        assert a.base_url == "http://h.test:1"
        b = bench.vlm_blank_rate.build_parser().parse_args(["--images", "x", "--ollama", "http://h.test:1"])
        assert b.base_url == "http://h.test:1" and b.backend == "ollama" and b.variants == ["current", "schema"]

    def test_backend_choices_enforced(self, bench):
        with pytest.raises(SystemExit):
            bench.vlm_burst_bench.build_parser().parse_args(["--images", "x", "--backend", "vllm"])
        with pytest.raises(SystemExit):
            bench.vlm_blank_rate.build_parser().parse_args(["--images", "x", "--backend", "vllm"])


class TestBlankRateOpenAI:
    def _run(self, bench, tmp_path, monkeypatch, replies, argv_extra=()):
        """Run vlm_blank_rate.main with the schema variant against a mocked server."""
        for i in range(len(replies)):
            _jpeg(tmp_path, f"f{i}.jpg", (i * 20, 10, 10))
        monkeypatch.setattr(bench.common, "BENCH_DIR", tmp_path / "out")
        monkeypatch.setattr(bench.vlm_blank_rate, "backend_healthy", lambda: True)
        monkeypatch.setattr(bench.vlm_blank_rate, "build_prompt", lambda: "PROMPT")
        calls = []
        it = iter(replies)

        def fake_urlopen(req, timeout=None):
            calls.append((req.full_url, json.loads(req.data)))
            nxt = next(it)
            if isinstance(nxt, Exception):
                raise nxt
            return _FakeResp(nxt)

        a = bench.vlm_blank_rate.build_parser().parse_args(
            ["--images", str(tmp_path), "--variants", "schema", "--backend", "openai",
             "--base-url", "http://m.test:8080/v1", "--model", "mdl", *argv_extra])
        with patch("urllib.request.urlopen", fake_urlopen):
            asyncio.run(bench.vlm_blank_rate.main(a))
        out = json.loads((tmp_path / "out" / "vlm_blank_rate.json").read_text())
        return out, calls

    def test_counts_ok_blank_and_errors(self, bench, tmp_path, monkeypatch):
        good = _openai_reply(json.dumps({"description": "x", "object_type": "vehicle", "confidence": 90}))
        fenced = _openai_reply('```json\n{"description": "y", "object_type": "person", "confidence": 5}\n```')
        blank_desc = _openai_reply(json.dumps({"description": "  ", "object_type": "none", "confidence": 0}))
        empty = _openai_reply("")
        bad_json = _openai_reply("this is not json")
        http_err = OSError("boom")
        out, calls = self._run(bench, tmp_path, monkeypatch, [good, fenced, blank_desc, empty, bad_json, http_err])
        s = out["schema"]
        assert out["backend"] == "openai"
        assert (s["n"], s["ok"], s["blank"], s["error"]) == (6, 2, 2, 2)
        assert s["object_type"] == {"vehicle": 1, "person": 1, "none": 1, "None": 1}
        assert s["errors"] == {"JSONDecodeError": 1, "OSError": 1}
        for url, body in calls:
            assert url == "http://m.test:8080/v1/chat/completions"
            assert body["model"] == "mdl"
            assert body["response_format"]["type"] == "json_schema"
            part = body["messages"][-1]["content"][1]
            assert part["image_url"]["url"].startswith("data:image/jpeg;base64,")

    def test_response_format_flag(self, bench, tmp_path, monkeypatch):
        good = _openai_reply(json.dumps({"description": "x", "object_type": "vehicle", "confidence": 1}))
        _, calls = self._run(bench, tmp_path, monkeypatch, [good], ["--response-format", "json_object"])
        assert calls[0][1]["response_format"] == {"type": "json_object"}

    def test_ollama_backend_still_uses_api_chat(self, bench, tmp_path, monkeypatch):
        _jpeg(tmp_path, "f0.jpg", (1, 2, 3))
        monkeypatch.setattr(bench.common, "BENCH_DIR", tmp_path / "out")
        monkeypatch.setattr(bench.vlm_blank_rate, "backend_healthy", lambda: True)
        monkeypatch.setattr(bench.vlm_blank_rate, "build_prompt", lambda: "PROMPT")
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append((req.full_url, json.loads(req.data)))
            return _FakeResp(_ollama_reply(json.dumps({"description": "x", "object_type": "vehicle", "confidence": 1})))

        a = bench.vlm_blank_rate.build_parser().parse_args(
            ["--images", str(tmp_path), "--variants", "schema", "--base-url", "http://o.test:11434/v1"])
        with patch("urllib.request.urlopen", fake_urlopen):
            asyncio.run(bench.vlm_blank_rate.main(a))
        url, body = calls[0]
        assert url == "http://o.test:11434/api/chat"
        assert body["format"] == bench.vlm_blank_rate.SCHEMA
        assert body["messages"][-1]["images"] and "response_format" not in body


class TestBurstOpenAI:
    def _run(self, bench, tmp_path, monkeypatch, handler, argv):
        for i in range(3):
            _jpeg(tmp_path, f"f{i}.jpg", (i * 40, 20, 20))
        monkeypatch.setattr(bench.common, "BENCH_DIR", tmp_path / "out")
        monkeypatch.setattr(bench.vlm_burst_bench, "backend_healthy", lambda: True)
        seen_names = []

        def fake_rss(name):
            seen_names.append(name)
            return 1234.0

        monkeypatch.setattr(bench.vlm_burst_bench, "process_rss_mb", fake_rss)
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append((req.full_url, json.loads(req.data)))
            return _FakeResp(handler(len(calls)))

        a = bench.vlm_burst_bench.build_parser().parse_args(["--images", str(tmp_path), "--prompt", "short", *argv])
        with patch("urllib.request.urlopen", fake_urlopen):
            asyncio.run(bench.vlm_burst_bench.main(a))
        out = json.loads((tmp_path / "out" / "vlm_burst.json").read_text())
        return out, calls, seen_names

    def test_openai_burst_accounting_and_rss_name(self, bench, tmp_path, monkeypatch):
        def handler(n):
            return _openai_reply("a sentence", prompt=100, completion=10, finish="length" if n == 3 else "stop")

        out, calls, names = self._run(bench, tmp_path, monkeypatch, handler,
                                      ["--backend", "openai", "--base-url", "http://m.test:8081/v1", "--burst", "4",
                                       "--process-name", "mlx_vlm", "--model", "mdl"])
        # 1 warm-up + 4 burst requests, all to the normalized OpenAI endpoint
        assert len(calls) == 5
        assert {u for u, _ in calls} == {"http://m.test:8081/v1/chat/completions"}
        assert all("response_format" not in b for _, b in calls)  # short prompt -> auto -> none
        assert out["backend"] == "openai" and out["process_name"] == "mlx_vlm"
        assert out["completed"] == 4 and out["errors"] == {}
        assert out["prompt_tokens_total"] == 400 and out["completion_tokens_total"] == 40
        assert out["truncated"] == 1  # request #3 overall is a burst request (warm-up is #1)
        assert out["process_rss_peak_mb"] == 1234
        assert out["max_side"] == 1024
        assert names and set(names) == {"mlx_vlm"}

    def test_multi_frame_sends_n_images(self, bench, tmp_path, monkeypatch):
        _, calls, _ = self._run(bench, tmp_path, monkeypatch, lambda n: _openai_reply("x"),
                                ["--backend", "openai", "--base-url", "http://m.test:8081", "--burst", "2",
                                 "--frames", "3", "--response-format", "json_object", "--max-side", "32"])
        for _, body in calls:
            parts = body["messages"][-1]["content"]
            assert [p["type"] for p in parts] == ["text", "image_url", "image_url", "image_url"]
            assert body["response_format"] == {"type": "json_object"}
        # consecutive frames differ within a request
        urls = [p["image_url"]["url"] for p in calls[1][1]["messages"][-1]["content"][1:]]
        assert len(set(urls)) == 3
        # --max-side is applied to every image before sending
        import base64 as _b64
        for u in urls:
            img = Image.open(io.BytesIO(_b64.b64decode(u.split(",", 1)[1])))
            assert max(img.size) <= 32

    def test_errors_are_counted_not_fatal(self, bench, tmp_path, monkeypatch):
        def handler(n):
            if n in (2, 4):
                return {"error": {"type": "oom", "message": "do not log me"}}
            return _openai_reply("x")

        out, calls, _ = self._run(bench, tmp_path, monkeypatch, handler,
                                  ["--backend", "openai", "--base-url", "http://m.test:8081", "--burst", "4"])
        assert len(calls) == 5
        assert out["completed"] == 2 and out["errors"] == {"ValueError": 2}
        assert out["service_s"]["n"] == 2

    def test_ollama_default_unchanged(self, bench, tmp_path, monkeypatch):
        out, calls, names = self._run(bench, tmp_path, monkeypatch, lambda n: _ollama_reply("x", 9, 3),
                                      ["--burst", "2", "--base-url", "http://o.test:11434"])
        assert {u for u, _ in calls} == {"http://o.test:11434/api/chat"}
        assert all(b["messages"][-1]["images"] and "format" not in b for _, b in calls)
        assert out["backend"] == "ollama" and out["process_name"] == "ollama"
        assert out["prompt_tokens_total"] == 18 and out["completion_tokens_total"] == 6
        assert set(names) == {"ollama"}


class TestHealthGuard:
    def test_single_blip_is_retried(self, bench):
        seq = iter([TimeoutError(), _FakeResp({"status": "healthy"})])

        def fake_urlopen(url, timeout=None):
            nxt = next(seq)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        with patch("urllib.request.urlopen", fake_urlopen):
            assert bench.common.backend_healthy(retry_delay=0) is True

    def test_persistent_failure_is_unhealthy(self, bench):
        calls = []

        def fake_urlopen(url, timeout=None):
            calls.append(1)
            raise TimeoutError()

        with patch("urllib.request.urlopen", fake_urlopen):
            assert bench.common.backend_healthy(attempts=3, retry_delay=0) is False
        assert len(calls) == 3

    def test_degraded_status_is_unhealthy(self, bench):
        with patch("urllib.request.urlopen", lambda url, timeout=None: _FakeResp({"status": "degraded"})):
            assert bench.common.backend_healthy(retry_delay=0) is False
