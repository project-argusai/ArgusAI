"""#691 Phase 3 PR3: ring frames in the Protect event / VLM path.

Covers ring hit (1 and 4 frames) -> stored detection-time key frame at
<= VLM_FRAME_MAX_SIDE -> frames passed to the VLM; ring miss / empty /
error / store failure -> the exact legacy snapshot flow; default-off ->
zero ring calls; the LOCAL_VLM_MAX_FRAMES cap; and sanitized errors.

All media is synthetic and generated in memory. No camera or network.
"""
import asyncio
import base64
import io
import logging
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from PIL import Image

from app.core.config import settings as app_settings
from app.services import protect_ring_frames as prf
from app.services.ai_types import AIResult
from app.services.local_vlm_fallback import (
    LocalVLMConfig,
    LocalVLMFallbackService,
    RedescribeJob,
    reset_local_vlm_fallback_service,
)
from app.services.packet_ring_buffer import ExtractedFrame, PacketRingBuffer
from app.services.protect_ai_pipeline import (
    ProtectAIPipeline,
    frames_to_base64,
    reset_protect_ai_pipeline,
    ring_vlm_frames,
)
from app.services.protect_media_service import ProtectMediaService, reset_protect_media_service
from app.services.snapshot_service import (
    RING_KEYFRAME_MIN_QUALITY,
    RING_KEYFRAME_TARGET_BYTES,
    SnapshotResult,
    SnapshotService,
)
from tests.test_services._synthetic_video import encode_packets

SECRET_URL = "rtsps://protect.invalid:7441/SeCrEtAlIaStOkEn?enableSrtp"
FPS = 15


def _settings(**kw):
    base = dict(
        PROTECT_STREAM_ENABLED=True,
        PROTECT_RING_ENABLED=True,
        VLM_FRAMES=1,
        VLM_WINDOW_SECONDS=1.0,
        # These tests drive the frame path with an explicit anchor; the forward
        # anchor offset has its own tests in test_protect_ring_anchor.py.
        VLM_ANCHOR_OFFSET_SECONDS=0.0,
        VLM_FRAME_MAX_SIDE=1280,
        LOCAL_VLM_MAX_FRAMES=8,
    )
    base.update(kw)
    return app_settings.model_copy(update=base)


def _camera(analysis_mode="multi_frame", stream_config=None, cid="cam-ring-1"):
    return SimpleNamespace(
        id=cid, name="Driveway", analysis_mode=analysis_mode, stream_config=stream_config,
        protect_camera_id="protect-cam-1",
    )


def _frame(ts, w=1280, h=720, level=120):
    return ExtractedFrame(timestamp=ts, width=w, height=h, image=np.full((h, w, 3), level, np.uint8))


class _StubManager:
    """Minimal ProtectStreamManager surface used by the event path."""

    def __init__(self, ring=None, frames=None, exc=None, delay=0.0):
        self.ring = ring
        self.frames = frames
        self.exc = exc
        self.delay = delay
        self.get_ring_calls = 0
        self.extract_calls = []

    def get_ring(self, camera_id):
        self.get_ring_calls += 1
        return self.ring

    async def extract_frames(self, camera_id, timestamp=None, num_frames=None, window_seconds=None, max_side=None):
        self.extract_calls.append(
            dict(timestamp=timestamp, num_frames=num_frames, window_seconds=window_seconds, max_side=max_side)
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        if self.frames is not None:
            return list(self.frames)
        max_frames = int(getattr(app_settings, "LOCAL_VLM_MAX_FRAMES", 8))
        return await asyncio.to_thread(
            self.ring.extract_frames, timestamp, num_frames, window_seconds, max_side, max_frames=max_frames
        )


class _FakeRing:
    def __init__(self, newest):
        self.newest = newest

    def time_range(self):
        return (self.newest - 5.0, self.newest)


@pytest.fixture(scope="module")
def hd_packets():
    # 1080p source so the stored key frame proves the <= 1280 downscale.
    return encode_packets(seconds=3, fps=FPS, gop=FPS, width=1920, height=1080)


@pytest.fixture
def hd_ring(hd_packets):
    packets, name, extradata, tb = hd_packets
    ring = PacketRingBuffer(max_seconds=10)
    ring.set_codec(name, extradata, tb)
    t0 = time.time() - 3.0
    for p in packets:
        ring.append(bytes(p), pts=p.pts, dts=p.dts, is_keyframe=p.is_keyframe, wall_ts=t0 + p.pts / FPS)
    return ring, t0


# --------------------------------------------------------------------------
# capture_event_frames
# --------------------------------------------------------------------------

class TestCaptureEventFrames:
    @pytest.mark.asyncio
    async def test_master_switch_off_touches_nothing(self):
        manager = MagicMock()
        with patch("app.core.database.get_db_session") as db:
            attempt = await prf.capture_event_frames(
                _camera(), datetime.now(timezone.utc), settings=_settings(PROTECT_STREAM_ENABLED=False),
                manager=manager,
            )
        assert attempt.reason == "disabled" and not attempt.hit
        assert manager.method_calls == []
        db.assert_not_called()

    @pytest.mark.asyncio
    async def test_ring_disabled_for_camera_never_reads_manager(self):
        manager = MagicMock()
        attempt = await prf.capture_event_frames(
            _camera(), time.time(), settings=_settings(PROTECT_RING_ENABLED=False),
            manager=manager, system_overrides={},
        )
        assert attempt.reason == "ring_disabled"
        assert manager.method_calls == []

    @pytest.mark.asyncio
    async def test_camera_override_can_turn_ring_off(self):
        manager = MagicMock()
        attempt = await prf.capture_event_frames(
            _camera(stream_config='{"ring_enabled": false}'), time.time(), settings=_settings(),
            manager=manager, system_overrides={},
        )
        assert attempt.reason == "ring_disabled"
        assert manager.method_calls == []

    @pytest.mark.asyncio
    async def test_no_camera(self):
        attempt = await prf.capture_event_frames(None, time.time(), settings=_settings(), system_overrides={})
        assert attempt.reason == "no_camera"

    @pytest.mark.asyncio
    async def test_no_live_ring(self):
        manager = _StubManager(ring=None)
        attempt = await prf.capture_event_frames(
            _camera(), time.time(), settings=_settings(), manager=manager, system_overrides={}
        )
        assert attempt.reason == "no_ring" and manager.extract_calls == []

    @pytest.mark.asyncio
    async def test_empty_window(self):
        now = time.time()
        manager = _StubManager(ring=_FakeRing(now + 5), frames=[])
        attempt = await prf.capture_event_frames(
            _camera(), now, settings=_settings(), manager=manager, system_overrides={}
        )
        assert attempt.reason == "empty" and attempt.capture is None
        assert attempt.frame_source == "fallback"

    @pytest.mark.asyncio
    async def test_error_is_class_name_only(self, caplog):
        now = time.time()
        manager = _StubManager(ring=_FakeRing(now + 5), exc=RuntimeError(f"open failed {SECRET_URL}"))
        caplog.set_level(logging.DEBUG)
        attempt = await prf.capture_event_frames(
            _camera(), now, settings=_settings(), manager=manager, system_overrides={}
        )
        prf.log_ring_attempt(attempt, "cam-ring-1", stored=False)
        assert attempt.reason == "error:RuntimeError"
        assert "SeCrEt" not in caplog.text and "rtsps://" not in caplog.text

    @pytest.mark.asyncio
    async def test_config_error_falls_back(self):
        with patch.object(prf, "_resolve", side_effect=ValueError(SECRET_URL)):
            attempt = await prf.capture_event_frames(_camera(), time.time(), settings=_settings())
        assert attempt.reason == "config_error:ValueError"
        assert "SeCrEt" not in attempt.reason

    @pytest.mark.asyncio
    async def test_extract_timeout(self):
        now = time.time()
        manager = _StubManager(ring=_FakeRing(now + 5), frames=[_frame(now)], delay=1.0)
        with patch.object(prf, "EXTRACT_TIMEOUT_SECONDS", 0.05):
            attempt = await prf.capture_event_frames(
                _camera(), now, settings=_settings(), manager=manager, system_overrides={}
            )
        assert attempt.reason == "timeout"

    @pytest.mark.asyncio
    async def test_local_vlm_max_frames_caps_request_and_result(self):
        now = time.time()
        frames = [_frame(now - 0.4 + i * 0.1) for i in range(6)]
        manager = _StubManager(ring=_FakeRing(now + 5), frames=frames)
        attempt = await prf.capture_event_frames(
            _camera(), now, settings=_settings(VLM_FRAMES=8, LOCAL_VLM_MAX_FRAMES=3),
            manager=manager, system_overrides={},
        )
        assert manager.extract_calls[0]["num_frames"] == 3
        assert attempt.hit and attempt.capture.count == 3

    @pytest.mark.asyncio
    async def test_passes_window_and_max_side_from_resolved_config(self):
        now = time.time()
        manager = _StubManager(ring=_FakeRing(now + 5), frames=[_frame(now)])
        attempt = await prf.capture_event_frames(
            _camera(stream_config='{"vlm_frames": 4, "vlm_window_seconds": 2.0}'), now,
            settings=_settings(VLM_FRAME_MAX_SIDE=960), manager=manager, system_overrides={},
        )
        call = manager.extract_calls[0]
        assert call == dict(timestamp=pytest.approx(now), num_frames=4, window_seconds=2.0, max_side=960)
        assert attempt.hit and attempt.capture.max_side == 960

    @pytest.mark.asyncio
    async def test_waits_briefly_for_window_end_then_extracts(self):
        now = time.time()
        ring = _FakeRing(now)  # newest packet is the event time; window end is +0.5 s

        async def _advance():
            await asyncio.sleep(0.15)
            ring.newest = now + 1.0

        manager = _StubManager(ring=ring, frames=[_frame(now)])
        start = time.monotonic()
        attempt, _ = await asyncio.gather(
            prf.capture_event_frames(_camera(), now, settings=_settings(), manager=manager, system_overrides={}),
            _advance(),
        )
        assert attempt.hit
        assert 0.1 <= time.monotonic() - start < prf.MAX_WINDOW_WAIT_SECONDS

    def test_key_frame_index_is_closest_to_detection_time(self):
        frames = [_frame(10.0), _frame(10.3), _frame(10.6), _frame(10.9)]
        assert prf.key_frame_index(frames, 10.55) == 2
        assert prf.key_frame_index(frames, 0.0) == 0
        assert prf.key_frame_index([], 1.0) == 0


# --------------------------------------------------------------------------
# Key frame storage
# --------------------------------------------------------------------------

def _textured(w, h, sigma, seed=0):
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:h, 0:w]
    base = np.stack([(x / w * 180 + 30), (y / h * 150 + 50), ((x + y) / (w + h) * 120 + 60)], -1)
    return np.clip(base + rng.normal(0, sigma, (h, w, 3)), 0, 255).astype(np.uint8)


class TestKeyFrameStorage:
    @pytest.mark.asyncio
    async def test_key_frame_saved_full_size_with_thumbnail_url(self, tmp_path):
        svc = SnapshotService(thumbnail_path=str(tmp_path))
        frames = [
            ExtractedFrame(timestamp=100.0 + i * 0.25, width=1280, height=720, image=_textured(1280, 720, 12, i))
            for i in range(4)
        ]
        ts = datetime(2026, 12, 2, 18, 0, 0, tzinfo=timezone.utc)
        result = await svc.process_ring_frames(frames, 1, "cam-1", "Driveway", ts, max_side=1280)
        assert result.frame_source == "ring" and result.ring_key_index == 1
        assert result.thumbnail_path.startswith("/api/v1/thumbnails/2026-12-02/cam-1_20261202_180000_")
        path = tmp_path / "2026-12-02" / result.thumbnail_path.rsplit("/", 1)[1]
        with Image.open(path) as img:
            assert img.size == (1280, 720)  # not a 320x180 thumbnail
        size = path.stat().st_size
        assert 100 * 1024 <= size <= RING_KEYFRAME_TARGET_BYTES
        # Same bytes go to the VLM as the key frame.
        assert base64.b64decode(result.image_base64) == path.read_bytes() == result.ring_frames[1]
        assert (result.width, result.height) == (1280, 720)
        assert len(result.ring_frames) == 4
        assert result.ring_frame_offsets == [0.0, 0.25, 0.5, 0.75]

    def test_busy_frame_steps_quality_down_to_target(self):
        img = Image.fromarray(_textured(1280, 720, 30))
        data = SnapshotService.encode_keyframe_jpeg(img)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=RING_KEYFRAME_MIN_QUALITY, optimize=True)
        assert len(data) <= RING_KEYFRAME_TARGET_BYTES or len(data) == len(buf.getvalue())

    @pytest.mark.asyncio
    async def test_oversized_frame_is_clamped_to_max_side(self, tmp_path):
        svc = SnapshotService(thumbnail_path=str(tmp_path))
        frames = [ExtractedFrame(timestamp=1.0, width=1920, height=1080, image=_textured(1920, 1080, 4))]
        result = await svc.process_ring_frames(frames, 0, "cam-1", "Driveway", datetime.now(timezone.utc), 1280)
        assert max(result.width, result.height) <= 1280

    @pytest.mark.asyncio
    async def test_store_failure_returns_none(self, tmp_path):
        svc = SnapshotService(thumbnail_path=str(tmp_path))
        with patch.object(SnapshotService, "_write_thumbnail_bytes", side_effect=OSError("disk full")):
            result = await svc.process_ring_frames([_frame(1.0)], 0, "cam-1", "Driveway", datetime.now(timezone.utc), 1280)
        assert result is None
        assert await svc.process_ring_frames([], 0, "cam-1", "Driveway", datetime.now(timezone.utc), 1280) is None


# --------------------------------------------------------------------------
# Media service: ring hit / miss / default-off
# --------------------------------------------------------------------------

@contextmanager
def _db_stub():
    yield MagicMock()


@pytest.fixture
def media_env(tmp_path):
    reset_protect_media_service()
    svc = ProtectMediaService()
    snap_svc = SnapshotService(thumbnail_path=str(tmp_path))
    legacy = SnapshotResult(
        image_base64="LEGACY", thumbnail_path="/api/v1/thumbnails/legacy.jpg", width=640, height=360,
        camera_id="cam-ring-1", timestamp=datetime.now(timezone.utc),
    )
    env = SimpleNamespace(svc=svc, snap_svc=snap_svc, legacy=legacy, tmp_path=tmp_path)
    yield env
    reset_protect_media_service()


async def _media(env, *, settings, manager, camera, analysis_mode="multi_frame", anchor=None,
                 is_doorbell_ring=False, anchor_jpeg=None):
    anchor = anchor or datetime.now(timezone.utc)
    get_manager = MagicMock(return_value=manager)
    with patch.object(prf, "_app_settings", return_value=settings), \
            patch("app.core.database.get_db_session", _db_stub), \
            patch("app.services.settings_service.SettingsService.get_stream_config_overrides", return_value={}), \
            patch("app.services.protect_stream_manager.get_protect_stream_manager", get_manager), \
            patch("app.services.protect_media_service.get_snapshot_service", return_value=env.snap_svc), \
            patch.object(env.svc, "_retrieve_snapshot", new_callable=AsyncMock, return_value=env.legacy) as snap, \
            patch.object(env.svc, "_download_clip", new_callable=AsyncMock,
                         return_value=(Path("/tmp/clip.mp4"), None)) as clip:
        bundle = await env.svc.get_media_for_event(
            controller_id="ctrl-1", protect_camera_id="protect-cam-1", camera_id="cam-ring-1",
            camera_name="Driveway", event_id="evt-1", event_timestamp=anchor,
            is_doorbell_ring=is_doorbell_ring, analysis_mode=analysis_mode, camera=camera,
            anchor_jpeg=anchor_jpeg,
        )
    return bundle, snap, clip, get_manager


class TestMediaServiceRing:
    @pytest.mark.asyncio
    async def test_one_frame_hit_stores_key_frame_and_skips_snapshot(self, media_env, hd_ring):
        ring, t0 = hd_ring
        manager = _StubManager(ring=ring)
        anchor = datetime.fromtimestamp(t0 + 1.5, tz=timezone.utc)
        bundle, snap, clip, _ = await _media(
            media_env, settings=_settings(VLM_FRAMES=1), manager=manager, camera=_camera("single_frame"),
            analysis_mode="single_frame", anchor=anchor,
        )
        result = bundle.snapshot_result
        assert bundle.frame_source == "ring" and bundle.anchor_source == "protect_ring"
        assert bundle.ring_reason == "hit"
        snap.assert_not_called()
        clip.assert_not_called()
        assert result.frame_source == "ring" and len(result.ring_frames) == 1
        assert (result.width, result.height) == (1280, 720)
        assert result.timestamp == anchor
        stored = media_env.tmp_path / anchor.strftime("%Y-%m-%d") / result.thumbnail_path.rsplit("/", 1)[1]
        with Image.open(stored) as img:
            assert img.size == (1280, 720) and img.size != (320, 180)

    @pytest.mark.asyncio
    async def test_four_frame_hit_multi_frame_skips_clip(self, media_env, hd_ring):
        ring, t0 = hd_ring
        manager = _StubManager(ring=ring)
        anchor = datetime.fromtimestamp(t0 + 1.5, tz=timezone.utc)
        bundle, snap, clip, _ = await _media(
            media_env, settings=_settings(VLM_FRAMES=4), manager=manager, camera=_camera(), anchor=anchor,
        )
        result = bundle.snapshot_result
        assert len(result.ring_frames) == 4
        assert 0 <= result.ring_key_index < 4
        offsets = result.ring_frame_offsets
        assert offsets[0] == 0.0 and offsets == sorted(offsets) and offsets[-1] <= 1.1
        for jpeg in result.ring_frames:
            with Image.open(io.BytesIO(jpeg)) as img:
                assert max(img.size) <= 1280
        snap.assert_not_called()
        clip.assert_not_called()  # the ring already supplied the multi-frame set
        assert bundle.clip_path is None

    @pytest.mark.asyncio
    async def test_four_frame_hit_video_native_still_downloads_clip(self, media_env, hd_ring):
        ring, t0 = hd_ring
        bundle, _, clip, _ = await _media(
            media_env, settings=_settings(VLM_FRAMES=4), manager=_StubManager(ring=ring),
            camera=_camera("video_native"), analysis_mode="video_native",
            anchor=datetime.fromtimestamp(t0 + 1.5, tz=timezone.utc),
        )
        clip.assert_called_once()
        assert bundle.frame_source == "ring"

    @pytest.mark.asyncio
    async def test_one_frame_hit_multi_frame_still_downloads_clip(self, media_env, hd_ring):
        ring, t0 = hd_ring
        bundle, _, clip, _ = await _media(
            media_env, settings=_settings(VLM_FRAMES=1), manager=_StubManager(ring=ring), camera=_camera(),
            anchor=datetime.fromtimestamp(t0 + 1.5, tz=timezone.utc),
        )
        clip.assert_called_once()
        assert bundle.frame_source == "ring"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("manager_kw, reason", [
        (dict(ring=None), "no_ring"),
        (dict(ring=_FakeRing(time.time() + 60), frames=[]), "empty"),
        (dict(ring=_FakeRing(time.time() + 60), exc=OSError(SECRET_URL)), "error:OSError"),
    ])
    async def test_miss_falls_back_to_exact_snapshot_flow(self, media_env, manager_kw, reason, caplog):
        caplog.set_level(logging.DEBUG)
        bundle, snap, clip, _ = await _media(
            media_env, settings=_settings(VLM_FRAMES=4), manager=_StubManager(**manager_kw), camera=_camera(),
        )
        assert bundle.snapshot_result is media_env.legacy
        assert bundle.frame_source == "fallback" and bundle.ring_reason == reason
        assert bundle.anchor_source == "processing_snapshot"
        snap.assert_called_once()
        clip.assert_called_once()
        assert "SeCrEt" not in caplog.text and "rtsps://" not in caplog.text

    @pytest.mark.asyncio
    async def test_miss_keeps_protect_detection_thumbnail_preference(self, media_env):
        provided = SnapshotResult(
            image_base64="ANCHOR", thumbnail_path="/api/v1/thumbnails/a.jpg", width=640, height=360,
            camera_id="cam-ring-1", timestamp=datetime.now(timezone.utc),
        )
        with patch.object(media_env.snap_svc, "process_provided_jpeg", new_callable=AsyncMock, return_value=provided):
            bundle, snap, _, _ = await _media(
                media_env, settings=_settings(), manager=_StubManager(ring=None), camera=_camera(),
                anchor_jpeg=b"jpeg",
            )
        assert bundle.snapshot_result is provided and bundle.anchor_source == "protect_thumbnail"
        snap.assert_not_called()

    @pytest.mark.asyncio
    async def test_key_frame_store_failure_falls_back(self, media_env, hd_ring):
        ring, t0 = hd_ring
        with patch.object(SnapshotService, "process_ring_frames", new_callable=AsyncMock, return_value=None):
            bundle, snap, _, _ = await _media(
                media_env, settings=_settings(), manager=_StubManager(ring=ring), camera=_camera(),
                anchor=datetime.fromtimestamp(t0 + 1.5, tz=timezone.utc),
            )
        assert bundle.snapshot_result is media_env.legacy and bundle.frame_source == "fallback"
        snap.assert_called_once()

    @pytest.mark.asyncio
    async def test_unexpected_ring_exception_never_breaks_event(self, media_env):
        with patch.object(prf, "capture_event_frames", new_callable=AsyncMock, side_effect=RuntimeError(SECRET_URL)):
            bundle, snap, _, _ = await _media(
                media_env, settings=_settings(), manager=_StubManager(ring=None), camera=_camera(),
            )
        assert bundle.snapshot_result is media_env.legacy
        assert bundle.ring_reason == "error:RuntimeError"

    @pytest.mark.asyncio
    async def test_default_off_zero_ring_calls_and_legacy_bundle(self, media_env):
        manager = MagicMock()
        with patch.object(SnapshotService, "process_ring_frames", new_callable=AsyncMock) as store:
            bundle, snap, clip, get_manager = await _media(
                media_env, settings=_settings(PROTECT_STREAM_ENABLED=False), manager=manager, camera=_camera(),
            )
        get_manager.assert_not_called()
        assert manager.method_calls == []
        store.assert_not_called()
        assert bundle.snapshot_result is media_env.legacy
        assert bundle.frame_source is None and bundle.ring_reason is None
        snap.assert_called_once()
        clip.assert_called_once()

    @pytest.mark.asyncio
    async def test_ring_disabled_zero_manager_calls(self, media_env):
        manager = MagicMock()
        bundle, snap, _, get_manager = await _media(
            media_env, settings=_settings(PROTECT_RING_ENABLED=False), manager=manager, camera=_camera(),
        )
        get_manager.assert_not_called()
        assert bundle.snapshot_result is media_env.legacy and bundle.ring_reason == "ring_disabled"
        snap.assert_called_once()

    @pytest.mark.asyncio
    async def test_legacy_callers_without_camera_never_try_the_ring(self, media_env):
        bundle, snap, _, get_manager = await _media(
            media_env, settings=_settings(), manager=MagicMock(), camera=None,
        )
        get_manager.assert_not_called()
        assert bundle.snapshot_result is media_env.legacy and bundle.frame_source is None

    @pytest.mark.asyncio
    async def test_doorbell_ring_does_not_wait_for_window(self, media_env):
        now = time.time()
        manager = _StubManager(ring=_FakeRing(now - 0.0), frames=[_frame(now)])
        start = time.monotonic()
        bundle, _, _, _ = await _media(
            media_env, settings=_settings(VLM_WINDOW_SECONDS=4.0), manager=manager, camera=_camera("single_frame"),
            analysis_mode="single_frame", anchor=datetime.fromtimestamp(now, tz=timezone.utc), is_doorbell_ring=True,
        )
        assert time.monotonic() - start < 1.0
        assert bundle.frame_source == "ring"


# --------------------------------------------------------------------------
# AI pipeline: ring frames -> VLM
# --------------------------------------------------------------------------

def _ok(provider="grok", description="A person walks up the driveway."):
    return AIResult(
        description=description, confidence=80, objects_detected=["person"], provider=provider,
        tokens_used=10, response_time_ms=900, cost_estimate=0.0, success=True, ai_confidence=80,
    )


def _jpeg(w=1280, h=720, level=100):
    buf = io.BytesIO()
    Image.fromarray(np.full((h, w, 3), level, np.uint8)).save(buf, format="JPEG")
    return buf.getvalue()


def _ring_snapshot(n):
    frames = [_jpeg(level=60 + i * 10) for i in range(n)]
    key = n // 2
    return SnapshotResult(
        image_base64=base64.b64encode(frames[key]).decode(), thumbnail_path="/api/v1/thumbnails/k.jpg",
        width=1280, height=720, camera_id="cam-ring-1", timestamp=datetime.now(timezone.utc),
        frame_source="ring", ring_frames=frames, ring_key_index=key,
        ring_frame_offsets=[round(i * 0.25, 3) for i in range(n)],
    )


@pytest.fixture
def pipeline():
    reset_protect_ai_pipeline()
    reset_local_vlm_fallback_service()
    yield ProtectAIPipeline()
    reset_protect_ai_pipeline()
    reset_local_vlm_fallback_service()


async def _submit(pipeline, camera, snapshot, *, clip_path=None, local_first=None, local=None):
    from app.services.local_first import LocalFirstConfig

    orch = MagicMock()
    orch.analyze_image = AsyncMock(return_value=_ok())
    orch.analyze_images = AsyncMock(return_value=_ok())
    service = MagicMock()
    service.describe_now = AsyncMock(return_value=local)
    config = local_first or LocalFirstConfig(enabled=False, max_wait_ms=1, min_confidence=50, daily_cloud_cap=0)
    with patch("app.services.vision_analysis_orchestrator.get_vision_analysis_orchestrator", return_value=orch), \
            patch("app.services.ai_service.ai_service") as ai, \
            patch("app.core.database.get_db_session"), \
            patch("app.services.local_first.LocalFirstConfig.from_settings", return_value=config), \
            patch("app.services.local_first._seed_from_db", return_value=0), \
            patch("app.services.local_vlm_fallback.get_local_vlm_fallback_service", return_value=service), \
            patch.object(pipeline, "_extract_frames_from_clip", new_callable=AsyncMock,
                         return_value=([b"clip-frame-1", b"clip-frame-2"], [0.0, 1.0])) as from_clip:
        ai.load_api_keys_from_db = AsyncMock()
        out = await pipeline.submit_snapshot_for_analysis(
            snapshot_result=snapshot, camera=camera, event_type="person", clip_path=clip_path,
        )
    return SimpleNamespace(out=out, orch=orch, service=service, from_clip=from_clip)


class TestPipelineRingFrames:
    @pytest.mark.asyncio
    async def test_four_ring_frames_go_to_multi_image_vlm(self, pipeline):
        snap = _ring_snapshot(4)
        run = await _submit(pipeline, _camera("multi_frame"), snap)
        assert run.out.success
        run.orch.analyze_image.assert_not_called()
        run.from_clip.assert_not_called()
        images = run.orch.analyze_images.await_args.kwargs["images"]
        assert images == snap.ring_frames
        assert run.orch.analyze_images.await_args.kwargs["subject_crop_count"] == 0
        assert pipeline.last_analysis_mode == "multi_frame" and pipeline.last_frame_count == 4
        assert pipeline.last_frame_source == "ring"
        assert pipeline._last_frame_timestamps == [0.0, 0.25, 0.5, 0.75]
        assert pipeline.last_fallback_reason is None

    @pytest.mark.asyncio
    async def test_ring_frames_preferred_over_clip_frames(self, pipeline):
        snap = _ring_snapshot(3)
        run = await _submit(pipeline, _camera("multi_frame"), snap, clip_path=Path("/tmp/c.mp4"))
        run.from_clip.assert_not_called()
        assert run.orch.analyze_images.await_args.kwargs["images"] == snap.ring_frames

    @pytest.mark.asyncio
    async def test_single_frame_camera_gets_key_frame_only(self, pipeline):
        snap = _ring_snapshot(4)
        run = await _submit(pipeline, _camera("single_frame"), snap)
        run.orch.analyze_images.assert_not_called()
        frame = run.orch.analyze_image.await_args.kwargs["frame"]
        assert frame.shape[:2] == (720, 1280)  # the 1280px key frame, not 320x180
        assert pipeline.last_analysis_mode == "single_frame" and pipeline.last_frame_count == 1
        assert pipeline.last_frame_source == "ring"

    @pytest.mark.asyncio
    async def test_one_ring_frame_multi_frame_camera_uses_clip_as_before(self, pipeline):
        snap = _ring_snapshot(1)
        run = await _submit(pipeline, _camera("multi_frame"), snap, clip_path=Path("/tmp/c.mp4"))
        run.from_clip.assert_called_once()
        assert run.orch.analyze_images.await_args.kwargs["images"] == [b"clip-frame-1", b"clip-frame-2"]

    @pytest.mark.asyncio
    async def test_legacy_snapshot_unchanged(self, pipeline):
        legacy = SnapshotResult(
            image_base64=base64.b64encode(_jpeg(640, 360)).decode(), thumbnail_path="/t.jpg", width=640,
            height=360, camera_id="cam-ring-1", timestamp=datetime.now(timezone.utc),
        )
        run = await _submit(pipeline, _camera("multi_frame"), legacy)
        run.orch.analyze_images.assert_not_called()
        run.orch.analyze_image.assert_called_once()
        assert pipeline.last_fallback_reason == "multi_frame_unavailable:no_clip"
        assert pipeline.last_frame_source == "snapshot"

    @pytest.mark.asyncio
    async def test_local_first_sends_all_ring_frames(self, pipeline):
        from app.services.local_first import LocalFirstConfig
        from app.services.local_vlm_fallback import PrimaryOutcome

        snap = _ring_snapshot(4)
        run = await _submit(
            pipeline, _camera("multi_frame"), snap,
            local_first=LocalFirstConfig(enabled=True, max_wait_ms=60_000, min_confidence=50, daily_cloud_cap=5),
            local=PrimaryOutcome(_ok(provider="local"), "ok", 0.1),
        )
        job = run.service.describe_now.await_args.args[0]
        assert [base64.b64decode(i) for i in job.images_base64] == snap.ring_frames
        assert job.image_base64 == snap.image_base64
        assert run.out.provider == "local"
        assert pipeline.last_analysis_mode == "multi_frame" and pipeline.last_frame_count == 4

    @pytest.mark.asyncio
    async def test_local_first_single_frame_camera_sends_key_frame_only(self, pipeline):
        from app.services.local_first import LocalFirstConfig
        from app.services.local_vlm_fallback import PrimaryOutcome

        run = await _submit(
            pipeline, _camera("single_frame"), _ring_snapshot(4),
            local_first=LocalFirstConfig(enabled=True, max_wait_ms=60_000, min_confidence=50, daily_cloud_cap=5),
            local=PrimaryOutcome(_ok(provider="local"), "ok", 0.1),
        )
        assert run.service.describe_now.await_args.args[0].images_base64 == []
        assert pipeline.last_analysis_mode == "single_frame" and pipeline.last_frame_count == 1


class TestRingVlmFrames:
    def test_rules(self):
        snap = _ring_snapshot(4)
        assert ring_vlm_frames(snap, _camera("multi_frame")) == snap.ring_frames
        assert ring_vlm_frames(snap, _camera("video_native")) == snap.ring_frames
        assert ring_vlm_frames(snap, _camera(None)) == snap.ring_frames  # unset -> multi_frame
        assert ring_vlm_frames(snap, _camera("single_frame")) == []
        assert ring_vlm_frames(_ring_snapshot(1), _camera()) == []
        assert ring_vlm_frames(SimpleNamespace(image_base64="x"), _camera()) == []

    def test_capped_at_local_vlm_max_frames(self):
        snap = _ring_snapshot(6)
        with patch.object(app_settings, "LOCAL_VLM_MAX_FRAMES", 3):
            assert ring_vlm_frames(snap, _camera()) == snap.ring_frames[:3]
        with patch.object(app_settings, "LOCAL_VLM_MAX_FRAMES", 1):
            assert ring_vlm_frames(snap, _camera()) == []

    def test_frames_to_base64(self):
        assert frames_to_base64([b"a", b"b"]) == ["YQ==", "Yg=="]


# --------------------------------------------------------------------------
# Local VLM multi-image request
# --------------------------------------------------------------------------

def _local_service(provider):
    return LocalVLMFallbackService(
        config=LocalVLMConfig(enabled=True, timeout_ms=60_000), provider=provider, session_factory=MagicMock(),
    )


def _b64(level):
    return base64.b64encode(_jpeg(320, 180, level)).decode()


class TestLocalMultiImage:
    @pytest.mark.asyncio
    async def test_multi_image_job_uses_one_multi_image_call(self):
        provider = MagicMock()
        provider.generate_description = AsyncMock(return_value=_ok(provider="local"))
        provider.generate_multi_image_description = AsyncMock(return_value=_ok(provider="local"))
        svc = _local_service(provider)
        job = RedescribeJob(
            event_id="live", image_base64=_b64(50), camera_id="c", camera_name="Driveway", event_type="person",
            images_base64=[_b64(40), _b64(50), _b64(60)],
        )
        with patch.object(LocalVLMFallbackService, "build_prompt", return_value="p") as prompt:
            outcome = await svc.describe_now(job, max_wait_s=30)
        assert outcome.reason == "ok"
        provider.generate_description.assert_not_called()
        sent = provider.generate_multi_image_description.await_args.args[0]
        assert len(sent) == 3
        assert prompt.call_args.kwargs["num_frames"] == 3

    @pytest.mark.asyncio
    async def test_cap_and_single_image_fallback(self):
        provider = MagicMock()
        provider.generate_description = AsyncMock(return_value=_ok(provider="local"))
        provider.generate_multi_image_description = AsyncMock(return_value=_ok(provider="local"))
        svc = _local_service(provider)
        images = [_b64(40 + i) for i in range(5)]
        job = RedescribeJob(event_id="live", image_base64=images[2], camera_id="c", camera_name="D",
                            event_type="person", images_base64=images)
        with patch.object(LocalVLMFallbackService, "build_prompt", return_value="p"), \
                patch.object(app_settings, "LOCAL_VLM_MAX_FRAMES", 2):
            await svc.redescribe(job)
        assert len(provider.generate_multi_image_description.await_args.args[0]) == 2
        # One image (or none) keeps the exact single-image call.
        job.images_base64 = [images[0]]
        with patch.object(LocalVLMFallbackService, "build_prompt", return_value="p"):
            await svc.redescribe(job)
        provider.generate_description.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_multi_image_errors_are_class_names(self):
        provider = MagicMock()
        provider.generate_multi_image_description = AsyncMock(side_effect=RuntimeError(SECRET_URL))
        svc = _local_service(provider)
        job = RedescribeJob(event_id="live", image_base64=_b64(1), camera_id="c", camera_name="D",
                            event_type="person", images_base64=[_b64(1), _b64(2)])
        with patch.object(LocalVLMFallbackService, "build_prompt", return_value="p"):
            result = await svc.redescribe(job)
        assert result.success is False and result.error == "RuntimeError"

    def test_build_prompt_multi_frame_mode(self):
        svc = _local_service(MagicMock())
        prompt_service = MagicMock()
        prompt_service.select_and_build_prompt.return_value = ("PROMPT", None)
        orch = SimpleNamespace(prompt_service=prompt_service)
        job = RedescribeJob(event_id="e", image_base64="x", camera_id="c", camera_name="D", event_type="person")
        with patch("app.services.vision_analysis_orchestrator.get_vision_analysis_orchestrator", return_value=orch):
            svc.build_prompt(job, num_frames=4)
            kwargs = prompt_service.select_and_build_prompt.call_args.kwargs
            assert kwargs["analysis_mode"] == "multi_frame" and kwargs["num_frames"] == 4
            svc.build_prompt(job)
            kwargs = prompt_service.select_and_build_prompt.call_args.kwargs
            assert kwargs["analysis_mode"] == "single_image" and kwargs["num_frames"] is None
