"""Anchoring of the Protect ring VLM window (empty-description fix).

A Protect event fires when detection starts, often before the subject is in
view, so a window centred on the start samples an empty scene. The window is
anchored at the detection peak when Protect gives one, otherwise
``vlm_anchor_offset_seconds`` after the start, and is then kept inside what the
ring actually holds. All timing is synthetic; no camera, network or stream.
"""
import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest

from app.core.config import settings as app_settings
from app.services import protect_ring_frames as prf
from app.services.packet_ring_buffer import ExtractedFrame
from app.services.protect_media_service import ProtectMediaService, reset_protect_media_service

T0 = 1_800_000_000.0  # arbitrary fixed epoch; the selection helpers are pure


# --------------------------------------------------------------------------
# select_anchor
# --------------------------------------------------------------------------

class TestSelectAnchor:
    def test_peak_wins_over_everything(self):
        ts, src = prf.select_anchor(event_ts=T0, peak=T0 + 2.0, start=T0, end=T0 + 6, offset=1.5)
        assert (ts, src) == (T0 + 2.0, prf.ANCHOR_PEAK)

    def test_peak_is_not_shifted_by_offset(self):
        ts, _ = prf.select_anchor(event_ts=T0, peak=T0 + 3.0, offset=5.0)
        assert ts == T0 + 3.0

    def test_no_peak_start_gets_forward_offset(self):
        ts, src = prf.select_anchor(event_ts=T0, start=T0, offset=1.5)
        assert (ts, src) == (T0 + 1.5, prf.ANCHOR_START_OFFSET)

    def test_zero_offset_restores_start_centred_behaviour(self):
        ts, src = prf.select_anchor(event_ts=T0, start=T0, offset=0.0)
        assert (ts, src) == (T0, prf.ANCHOR_START)

    def test_negative_offset_is_treated_as_zero(self):
        ts, _ = prf.select_anchor(event_ts=T0, start=T0, offset=-3.0)
        assert ts == T0

    def test_short_event_anchors_at_its_midpoint_not_after_its_end(self):
        ts, src = prf.select_anchor(event_ts=T0, start=T0, end=T0 + 1.0, offset=1.5)
        assert (ts, src) == (T0 + 0.5, prf.ANCHOR_START_OFFSET)

    def test_long_event_with_end_still_uses_offset(self):
        ts, _ = prf.select_anchor(event_ts=T0, start=T0, end=T0 + 20.0, offset=1.5)
        assert ts == T0 + 1.5

    def test_end_before_start_is_bad_data_and_ignored(self):
        ts, src = prf.select_anchor(event_ts=T0, start=T0, end=T0 - 1.0, offset=1.5)
        assert (ts, src) == (T0 + 1.5, prf.ANCHOR_START_OFFSET)

    def test_end_equal_to_start_is_a_point_event_anchored_at_the_start(self):
        ts, src = prf.select_anchor(event_ts=T0, start=T0, end=T0, offset=1.5)
        assert (ts, src) == (T0, prf.ANCHOR_START)

    def test_peak_just_outside_a_point_event_is_ignored(self):
        ts, src = prf.select_anchor(event_ts=T0, peak=T0 + 10, start=T0, end=T0, offset=1.5)
        assert (ts, src) == (T0, prf.ANCHOR_START)

    # peak validation -------------------------------------------------------

    @pytest.mark.parametrize("peak", [T0 - 2.0, T0, T0 + 3.0, T0 + 5.0, T0 + 7.0])
    def test_peak_inside_start_end_with_tolerance_is_used(self, peak):
        ts, src = prf.select_anchor(event_ts=T0, peak=peak, start=T0, end=T0 + 5.0, offset=1.5)
        assert (ts, src) == (peak, prf.ANCHOR_PEAK)

    @pytest.mark.parametrize("peak", [T0 - 2.1, T0 + 7.1, T0 + 48.0, T0 - 3600.0])
    def test_peak_outside_start_end_is_ignored_for_start_rules(self, peak):
        ts, src = prf.select_anchor(event_ts=T0, peak=peak, start=T0, end=T0 + 5.0, offset=1.5)
        assert (ts, src) == (T0 + 1.5, prf.ANCHOR_START_OFFSET)

    def test_peak_with_unknown_end_is_used_up_to_30s_after_start(self):
        assert prf.select_anchor(event_ts=T0, peak=T0 + 30.0, start=T0)[1] == prf.ANCHOR_PEAK
        ts, src = prf.select_anchor(event_ts=T0, peak=T0 + 30.5, start=T0, offset=1.5)
        assert (ts, src) == (T0 + 1.5, prf.ANCHOR_START_OFFSET)

    def test_peak_before_start_beyond_tolerance_with_unknown_end_is_ignored(self):
        ts, src = prf.select_anchor(event_ts=T0, peak=T0 - 5.0, start=T0, offset=1.5)
        assert (ts, src) == (T0 + 1.5, prf.ANCHOR_START_OFFSET)

    def test_implausible_peak_with_end_only_falls_back_to_end_rule(self):
        ts, src = prf.select_anchor(event_ts=T0, peak=T0 + 200, end=T0 + 4.0, window=2.0, offset=1.5)
        assert (ts, src) == (T0 + 3.0, prf.ANCHOR_END)
        assert prf.select_anchor(event_ts=T0, peak=T0 + 3.0, end=T0 + 4.0, window=2.0)[1] == prf.ANCHOR_PEAK

    def test_peak_with_no_start_or_end_is_trusted(self):
        assert prf.select_anchor(event_ts=T0, peak=T0 + 100.0) == (T0 + 100.0, prf.ANCHOR_PEAK)

    def test_end_before_start_does_not_invalidate_a_good_peak(self):
        ts, src = prf.select_anchor(event_ts=T0, peak=T0 + 2.0, start=T0, end=T0 - 9.0)
        assert (ts, src) == (T0 + 2.0, prf.ANCHOR_PEAK)

    def test_end_only_ends_the_window_at_the_end(self):
        ts, src = prf.select_anchor(event_ts=T0, end=T0 + 4.0, window=2.0, offset=1.5)
        assert (ts, src) == (T0 + 3.0, prf.ANCHOR_END)

    def test_nothing_known_uses_event_time_plus_offset(self):
        ts, src = prf.select_anchor(event_ts=T0, offset=1.5)
        assert (ts, src) == (T0 + 1.5, prf.ANCHOR_EVENT_TIME)

    def test_nothing_known_and_no_offset_is_event_time(self):
        assert prf.select_anchor(event_ts=T0) == (T0, prf.ANCHOR_EVENT_TIME)


# --------------------------------------------------------------------------
# clamp_anchor_to_ring
# --------------------------------------------------------------------------

class TestClampAnchor:
    def test_inside_the_ring_is_unchanged(self):
        assert prf.clamp_anchor_to_ring(T0, 1.0, (T0 - 5, T0 + 5)) == T0

    def test_window_past_newest_packet_is_pulled_back(self):
        # newest packet is T0 + 0.8; a 1 s window must end there, so centre at +0.3
        assert prf.clamp_anchor_to_ring(T0 + 1.5, 1.0, (T0 - 5, T0 + 0.8)) == pytest.approx(T0 + 0.3)

    def test_window_before_oldest_packet_is_pushed_forward(self):
        assert prf.clamp_anchor_to_ring(T0 - 5.4, 1.0, (T0 - 5, T0 + 5)) == pytest.approx(T0 - 4.5)

    def test_ring_shorter_than_window_is_centred(self):
        assert prf.clamp_anchor_to_ring(T0 + 1.0, 4.0, (T0, T0 + 2.0)) == pytest.approx(T0 + 1.0)
        assert prf.clamp_anchor_to_ring(T0 + 2.0, 4.0, (T0, T0 + 2.0)) == pytest.approx(T0 + 1.0)

    def test_far_outside_the_ring_is_left_alone_so_it_misses(self):
        far = T0 + 60.0
        assert prf.clamp_anchor_to_ring(far, 1.0, (T0 - 5, T0 + 5)) == far
        old = T0 - 60.0
        assert prf.clamp_anchor_to_ring(old, 1.0, (T0 - 5, T0 + 5)) == old

    def test_no_range_is_a_no_op(self):
        assert prf.clamp_anchor_to_ring(T0, 1.0, None) == T0


# --------------------------------------------------------------------------
# capture_event_frames wiring
# --------------------------------------------------------------------------

def _settings(**kw):
    base = dict(
        PROTECT_STREAM_ENABLED=True,
        PROTECT_RING_ENABLED=True,
        VLM_FRAMES=2,
        VLM_WINDOW_SECONDS=1.0,
        VLM_ANCHOR_OFFSET_SECONDS=1.5,
        VLM_FRAME_MAX_SIDE=1280,
        LOCAL_VLM_MAX_FRAMES=8,
    )
    base.update(kw)
    return app_settings.model_copy(update=base)


def _camera(stream_config=None):
    return SimpleNamespace(id="cam-anchor-1", name="Cam", analysis_mode="multi_frame", stream_config=stream_config)


def _frame(ts):
    return ExtractedFrame(timestamp=ts, width=64, height=36, image=np.zeros((36, 64, 3), np.uint8))


class _Ring:
    def __init__(self, oldest, newest):
        self.oldest, self.newest = oldest, newest

    def time_range(self):
        return (self.oldest, self.newest)


class _Manager:
    def __init__(self, ring, frames=None):
        self.ring = ring
        self.frames = frames
        self.calls = []

    def get_ring(self, camera_id):
        return self.ring

    async def extract_frames(self, camera_id, timestamp=None, num_frames=None, window_seconds=None, max_side=None):
        self.calls.append(dict(timestamp=timestamp, num_frames=num_frames, window_seconds=window_seconds))
        if self.frames is not None:
            return list(self.frames)
        return [_frame(timestamp - 0.25), _frame(timestamp + 0.25)]


async def _capture(manager, anchor, **kw):
    return await prf.capture_event_frames(
        _camera(kw.pop("stream_config", None)), anchor,
        settings=kw.pop("settings", _settings()), manager=manager, system_overrides={}, **kw,
    )


class TestCaptureAnchoring:
    @pytest.mark.asyncio
    async def test_start_only_event_is_sampled_after_the_start(self):
        manager = _Manager(_Ring(T0 - 5, T0 + 10))
        attempt = await _capture(manager, T0, start=T0)
        assert attempt.hit
        assert manager.calls[0]["timestamp"] == pytest.approx(T0 + 1.5)
        assert attempt.anchor_source == prf.ANCHOR_START_OFFSET
        assert attempt.capture.anchor_ts == pytest.approx(T0 + 1.5)
        assert attempt.capture.anchor_shift_seconds == 0.0

    @pytest.mark.asyncio
    async def test_peak_is_used_as_is(self):
        manager = _Manager(_Ring(T0 - 5, T0 + 10))
        attempt = await _capture(manager, T0, peak=T0 + 2.2, start=T0, end=T0 + 5)
        assert manager.calls[0]["timestamp"] == pytest.approx(T0 + 2.2)
        assert attempt.anchor_source == prf.ANCHOR_PEAK

    @pytest.mark.asyncio
    async def test_implausible_peak_is_ignored_end_to_end(self):
        manager = _Manager(_Ring(T0 - 5, T0 + 10))
        attempt = await _capture(manager, T0, peak=T0 + 48.0, start=T0, end=T0 + 5.0)
        assert manager.calls[0]["timestamp"] == pytest.approx(T0 + 1.5)
        assert attempt.anchor_source == prf.ANCHOR_START_OFFSET

    @pytest.mark.asyncio
    async def test_end_only(self):
        manager = _Manager(_Ring(T0 - 5, T0 + 10))
        attempt = await _capture(manager, T0, end=T0 + 4.0)
        assert manager.calls[0]["timestamp"] == pytest.approx(T0 + 3.5)  # 1 s window ends at the end
        assert attempt.anchor_source == prf.ANCHOR_END

    @pytest.mark.asyncio
    async def test_event_time_only_keeps_working_with_offset(self):
        manager = _Manager(_Ring(T0 - 5, T0 + 10))
        attempt = await _capture(manager, T0)
        assert manager.calls[0]["timestamp"] == pytest.approx(T0 + 1.5)
        assert attempt.anchor_source == prf.ANCHOR_EVENT_TIME

    @pytest.mark.asyncio
    async def test_offset_zero_in_config_matches_old_behaviour(self):
        manager = _Manager(_Ring(T0 - 5, T0 + 10))
        await _capture(manager, T0, start=T0, settings=_settings(VLM_ANCHOR_OFFSET_SECONDS=0.0))
        assert manager.calls[0]["timestamp"] == pytest.approx(T0)

    @pytest.mark.asyncio
    async def test_camera_override_wins_over_env_offset(self):
        manager = _Manager(_Ring(T0 - 5, T0 + 10))
        await _capture(manager, T0, start=T0, stream_config='{"vlm_anchor_offset_seconds": 3.0}')
        assert manager.calls[0]["timestamp"] == pytest.approx(T0 + 3.0)

    @pytest.mark.asyncio
    async def test_doorbell_ring_skips_the_offset(self):
        manager = _Manager(_Ring(T0 - 5, T0 + 10))
        attempt = await _capture(manager, T0, start=T0, apply_anchor_offset=False)
        assert manager.calls[0]["timestamp"] == pytest.approx(T0)
        assert attempt.anchor_source == prf.ANCHOR_START

    @pytest.mark.asyncio
    async def test_window_is_clamped_to_the_newest_packet(self):
        # ring stops 0.8 s after the start; the wanted 1.5 s anchor is pulled back
        manager = _Manager(_Ring(T0 - 5, T0 + 0.8))
        attempt = await _capture(manager, T0, start=T0, wait_for_window=False)
        assert manager.calls[0]["timestamp"] == pytest.approx(T0 + 0.3)
        assert attempt.capture.anchor_shift_seconds == pytest.approx(-1.2)
        assert attempt.capture.anchor_ts == pytest.approx(T0 + 0.3)

    @pytest.mark.asyncio
    async def test_old_peak_is_clamped_to_the_oldest_packet(self):
        manager = _Manager(_Ring(T0, T0 + 10))
        await _capture(manager, T0 - 1, peak=T0 - 0.2, wait_for_window=False)
        assert manager.calls[0]["timestamp"] == pytest.approx(T0 + 0.5)

    @pytest.mark.asyncio
    async def test_event_far_outside_the_ring_still_falls_back(self):
        manager = _Manager(_Ring(T0, T0 + 10), frames=[])
        attempt = await _capture(manager, T0 - 120, start=T0 - 120, wait_for_window=False)
        assert attempt.reason == "empty" and not attempt.hit
        assert attempt.frame_source == "fallback"
        assert manager.calls[0]["timestamp"] == pytest.approx(T0 - 120 + 1.5)  # not dragged into the ring

    @pytest.mark.asyncio
    async def test_waits_for_the_shifted_window_to_be_buffered(self):
        now = time.time()
        ring = _Ring(now - 5, now)

        async def _advance():
            await asyncio.sleep(0.2)
            ring.newest = now + 3.0

        manager = _Manager(ring)
        began = time.monotonic()
        attempt, _ = await asyncio.gather(_capture(manager, now, start=now), _advance())
        assert attempt.hit
        assert manager.calls[0]["timestamp"] == pytest.approx(now + 1.5)
        assert 0.15 <= time.monotonic() - began < prf.MAX_WINDOW_WAIT_SECONDS

    @pytest.mark.asyncio
    async def test_wait_is_bounded_and_the_stalled_ring_is_clamped(self):
        now = time.time()
        manager = _Manager(_Ring(now - 5, now))  # never advances
        began = time.monotonic()
        with patch.object(prf, "MAX_WINDOW_WAIT_SECONDS", 0.3):
            attempt = await _capture(manager, now, start=now)
        assert time.monotonic() - began < 1.5
        assert attempt.hit
        assert manager.calls[0]["timestamp"] == pytest.approx(now - 0.5)

    @pytest.mark.asyncio
    async def test_key_frame_follows_the_effective_anchor(self):
        frames = [_frame(T0 + 1.0), _frame(T0 + 1.5), _frame(T0 + 2.0)]
        manager = _Manager(_Ring(T0 - 5, T0 + 10), frames=frames)
        attempt = await _capture(manager, T0, start=T0)
        assert attempt.capture.key_index == 1

    @pytest.mark.asyncio
    async def test_naive_datetimes_are_read_as_utc(self):
        manager = _Manager(_Ring(T0 - 5, T0 + 10))
        naive = datetime.fromtimestamp(T0, tz=timezone.utc).replace(tzinfo=None)
        await _capture(manager, naive, start=naive)
        assert manager.calls[0]["timestamp"] == pytest.approx(T0 + 1.5)

    def test_log_carries_only_safe_anchor_fields(self, caplog):
        import logging

        caplog.set_level(logging.INFO)
        attempt = prf.RingAttempt(reason="empty", anchor_source=prf.ANCHOR_START_OFFSET)
        prf.log_ring_attempt(attempt, "cam-anchor-1", stored=False)
        assert "anchor=start_offset" in caplog.text


# --------------------------------------------------------------------------
# media service passes Protect timing through
# --------------------------------------------------------------------------

class TestMediaServicePassesTiming:
    @pytest.mark.asyncio
    async def test_peak_start_end_reach_the_ring_capture(self):
        reset_protect_media_service()
        svc = ProtectMediaService()
        start = datetime.fromtimestamp(T0, tz=timezone.utc)
        detection = SimpleNamespace(start=start, end=None, peak=datetime.fromtimestamp(T0 + 2, tz=timezone.utc))
        miss = prf.RingAttempt(reason="no_ring")
        with patch.object(prf, "capture_event_frames", new=AsyncMock(return_value=miss)) as cap, \
                patch.object(svc, "_retrieve_snapshot", new=AsyncMock(return_value=None)):
            await svc.get_media_for_event(
                "ctl", "pcam", "cam", "Cam", "evt", start, detection=detection, camera=_camera(),
            )
        kwargs = cap.call_args.kwargs
        assert kwargs["peak"] == detection.peak and kwargs["start"] == start and kwargs["end"] is None
        assert kwargs["apply_anchor_offset"] is True
        assert cap.call_args.args[1] == start

    @pytest.mark.asyncio
    async def test_doorbell_ring_neither_waits_nor_offsets(self):
        reset_protect_media_service()
        svc = ProtectMediaService()
        start = datetime.fromtimestamp(T0, tz=timezone.utc)
        miss = prf.RingAttempt(reason="no_ring")
        with patch.object(prf, "capture_event_frames", new=AsyncMock(return_value=miss)) as cap, \
                patch.object(svc, "_retrieve_snapshot", new=AsyncMock(return_value=None)):
            await svc.get_media_for_event(
                "ctl", "pcam", "cam", "Cam", "evt", start, is_doorbell_ring=True, camera=_camera(),
            )
        assert cap.call_args.kwargs["apply_anchor_offset"] is False
        assert cap.call_args.kwargs["wait_for_window"] is False


# --------------------------------------------------------------------------
# real ring (synthetic H.264), start-only event
# --------------------------------------------------------------------------

class TestRealRingForwardWindow:
    @pytest.mark.asyncio
    async def test_frames_come_from_after_the_event_start(self):
        from app.services.packet_ring_buffer import PacketRingBuffer
        from tests.test_services._synthetic_video import encode_packets

        packets, name, extradata, tb = encode_packets(seconds=4, fps=15, gop=15, width=320, height=180)
        ring = PacketRingBuffer(max_seconds=10)
        ring.set_codec(name, extradata, tb)
        t0 = time.time() - 4.0
        for p in packets:
            ring.append(bytes(p), pts=p.pts, dts=p.dts, is_keyframe=p.is_keyframe, wall_ts=t0 + p.pts / 15)

        class _RealManager(_Manager):
            async def extract_frames(self, camera_id, timestamp=None, num_frames=None, window_seconds=None, max_side=None):
                return await asyncio.to_thread(ring.extract_frames, timestamp, num_frames, window_seconds, max_side)

        attempt = await _capture(_RealManager(ring), t0, start=t0, settings=_settings(VLM_FRAMES=3, VLM_WINDOW_SECONDS=1.0))
        assert attempt.hit and attempt.capture.count == 3
        stamps = [f.timestamp for f in attempt.capture.frames]
        assert min(stamps) >= t0 + 0.9 and max(stamps) <= t0 + 2.1
        legacy = await _capture(
            _RealManager(ring), t0, start=t0,
            settings=_settings(VLM_FRAMES=3, VLM_WINDOW_SECONDS=1.0, VLM_ANCHOR_OFFSET_SECONDS=0.0),
        )
        assert min(f.timestamp for f in legacy.capture.frames) < t0 + 0.6  # the old window straddled the start
