"""Detection-time frames from the Protect High-channel ring (#691 Phase 3 PR3).

On a Protect event the media service asks :func:`capture_event_frames` for
``vlm_frames`` frames over ``vlm_window_seconds`` around an anchor time, at
``<= VLM_FRAME_MAX_SIDE``. The anchor is the detection peak when Protect gives
one; otherwise it sits ``vlm_anchor_offset_seconds`` after the event start
(see :func:`select_anchor`), because the event usually fires before the subject
is in view and a start-centred window then samples an empty scene. Any miss
(master switch off, ring off for the camera, no live ring, empty window, decode
error, timeout) returns an attempt with no capture and a short reason code, and
the caller keeps the existing snapshot/clip flow unchanged.

Nothing here is timer-driven: it only runs for a Protect event. The ring is
read, never written, and no stream URL or token is ever touched or logged.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, List, Optional, Tuple

logger = logging.getLogger(__name__)

FRAME_SOURCE_RING = "ring"
FRAME_SOURCE_FALLBACK = "fallback"

ANCHOR_PEAK = "peak"
ANCHOR_START = "start"
ANCHOR_START_OFFSET = "start_offset"
ANCHOR_END = "end"
ANCHOR_EVENT_TIME = "event_time"

# Longest we wait for the ring to receive packets past the end of the
# requested window (the event usually arrives at detection time, so the
# window, shifted forward by the anchor offset, is still in the future).
MAX_WINDOW_WAIT_SECONDS = 4.0
# The anchor may be moved at most this far to keep the window inside the
# retained ring (ring stalled or oldest packets evicted). A larger gap means
# the ring does not cover this event, and the caller falls back as before.
MAX_ANCHOR_SHIFT_SECONDS = 3.0
# A Protect peak is trusted only when it lies within the event: this far before
# the start or after the end, or, when the end is unknown, at most
# PEAK_MAX_AFTER_START_SECONDS after the start. Anything else is bad data (or a
# clock mix-up) and the start/end rules are used instead.
PEAK_TOLERANCE_SECONDS = 2.0
PEAK_MAX_AFTER_START_SECONDS = 30.0
WINDOW_WAIT_POLL_SECONDS = 0.1
# Hard bound on one decode (runs on a worker thread).
EXTRACT_TIMEOUT_SECONDS = 5.0


@dataclass
class RingCapture:
    """Frames decoded from the ring for one event (chronological)."""

    frames: List[Any]  # List[ExtractedFrame]
    key_index: int
    anchor_ts: float
    requested: int
    window_seconds: float
    max_side: int
    anchor_source: str = ANCHOR_EVENT_TIME
    anchor_shift_seconds: float = 0.0

    @property
    def key_frame(self) -> Any:
        return self.frames[self.key_index]

    @property
    def count(self) -> int:
        return len(self.frames)


@dataclass
class RingAttempt:
    """Outcome of one ring lookup. ``capture`` is None on any miss."""

    reason: str
    capture: Optional[RingCapture] = None
    extraction_ms: int = 0
    effective: Any = field(default=None, repr=False)
    anchor_source: Optional[str] = None

    @property
    def hit(self) -> bool:
        return self.capture is not None and self.capture.count > 0

    @property
    def frame_source(self) -> str:
        return FRAME_SOURCE_RING if self.hit else FRAME_SOURCE_FALLBACK


def _app_settings() -> Any:
    from app.core.config import settings

    return settings


def _epoch(value: Any) -> float:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    if value is None:
        return time.time()
    return float(value)


def _optional_epoch(value: Any) -> Optional[float]:
    return None if value is None else _epoch(value)


def peak_is_plausible(peak: float, start: Optional[float], end: Optional[float]) -> bool:
    """Whether ``peak`` lies inside the event ``[start, end]`` (with tolerance).

    ``end`` is only used when it is after ``start`` (see :func:`select_anchor`).
    With neither bound there is nothing to check against and the peak is used.
    """
    end = _usable_end(start, end)
    tol = PEAK_TOLERANCE_SECONDS
    if start is not None and end is not None:
        return start - tol <= peak <= end + tol
    if start is not None:
        return start - tol <= peak <= start + PEAK_MAX_AFTER_START_SECONDS
    if end is not None:
        return end - PEAK_MAX_AFTER_START_SECONDS <= peak <= end + tol
    return True


def _usable_end(start: Optional[float], end: Optional[float]) -> Optional[float]:
    """``end`` unless it is before ``start`` (bad data, treated as unknown).
    ``end == start`` is kept: a zero-length point event."""
    if end is None:
        return None
    if start is not None and end < start:
        return None
    return end


def select_anchor(
    *,
    event_ts: float,
    peak: Optional[float] = None,
    start: Optional[float] = None,
    end: Optional[float] = None,
    window: float = 1.0,
    offset: float = 0.0,
) -> Tuple[float, str]:
    """Pick the time the VLM window is centred on. Returns ``(epoch, source)``.

    * ``peak``: Protect's best-detection time. Used as is when it lies inside
      the event (:func:`peak_is_plausible`); an implausible peak is ignored and
      the rules below apply.
    * ``start`` (no peak): ``start + offset``, pulled back to the middle of
      ``[start, end]`` when the event already ended sooner than that, so a short
      event is sampled inside itself rather than after it. ``end == start`` is a
      zero-length point event: the anchor is the start itself (no offset, since
      there is no later moment in the event to move to). ``end < start`` is bad
      data and is treated as an unknown end.
    * ``end`` only: ``end - window / 2``, so the window finishes at the end.
    * nothing: ``event_ts + offset`` (a state-change event has no detection
      timing, so "now" is the detection time).

    ``offset`` is clamped to be non-negative; 0 reproduces centring on the start.
    """
    offset = max(0.0, float(offset or 0.0))
    end = _usable_end(start, end)
    if peak is not None and peak_is_plausible(peak, start, end):
        return float(peak), ANCHOR_PEAK
    if start is not None:
        anchor = start + offset
        if end is not None:
            anchor = min(anchor, start + (end - start) / 2.0)
        return anchor, (ANCHOR_START_OFFSET if anchor > start else ANCHOR_START)
    if end is not None:
        return end - max(0.0, float(window or 0.0)) / 2.0, ANCHOR_END
    return event_ts + offset, ANCHOR_EVENT_TIME


def clamp_anchor_to_ring(anchor: float, window: float, ring_range: Any) -> float:
    """Move ``anchor`` so ``[anchor - window/2, anchor + window/2]`` lies inside
    the retained ring ``ring_range = (oldest, newest)``.

    Only small corrections are made (``MAX_ANCHOR_SHIFT_SECONDS``): when the
    window is further outside the ring than that, the anchor is returned
    unchanged and extraction misses as it always did. A ring shorter than the
    window is centred.
    """
    if not ring_range:
        return anchor
    lo, hi = float(ring_range[0]), float(ring_range[1])
    half = max(0.0, float(window or 0.0)) / 2.0
    if hi - lo <= 2.0 * half:
        target = (lo + hi) / 2.0
    else:
        target = min(max(anchor, lo + half), hi - half)
    if abs(target - anchor) > MAX_ANCHOR_SHIFT_SECONDS:
        return anchor
    return target


def key_frame_index(frames: List[Any], anchor_ts: float) -> int:
    """Index of the frame closest to the detection time (middle on ties)."""
    if not frames:
        return 0
    best = min(abs(float(getattr(f, "timestamp", anchor_ts)) - anchor_ts) for f in frames)
    near = [i for i, f in enumerate(frames) if abs(float(getattr(f, "timestamp", anchor_ts)) - anchor_ts) == best]
    return near[len(near) // 2]


def _resolve(camera: Any, settings: Any, system_overrides: Any) -> Any:
    from app.services.stream_config import resolve_stream_config

    if system_overrides is not None:
        return resolve_stream_config(camera, settings, system_overrides=system_overrides)
    from app.core.database import get_db_session

    with get_db_session() as db:
        return resolve_stream_config(camera, settings, db=db)


async def _wait_for_window(ring: Any, end_ts: float, max_wait: float) -> None:
    """Wait (bounded) until the ring holds packets past ``end_ts``."""
    if max_wait <= 0:
        return
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        rng = ring.time_range()
        if rng is None or rng[1] >= end_ts:
            return
        await asyncio.sleep(WINDOW_WAIT_POLL_SECONDS)


async def capture_event_frames(
    camera: Any,
    anchor: Any,
    *,
    settings: Any = None,
    manager: Any = None,
    system_overrides: Any = None,
    wait_for_window: bool = True,
    peak: Any = None,
    start: Any = None,
    end: Any = None,
    apply_anchor_offset: bool = True,
) -> RingAttempt:
    """Try to take this event's frames from the camera's ring. Never raises.

    Args:
        camera: the ``Camera`` row (its ``stream_config`` is resolved).
        anchor: event time (aware/naive-UTC ``datetime`` or epoch seconds); the
            fallback anchor when ``peak``/``start``/``end`` are all absent.
        settings: ``Settings``; defaults to the app-wide one.
        manager: ``ProtectStreamManager``; defaults to the singleton. Only
            consulted when the master switch is on and the camera's ring
            resolves enabled.
        system_overrides: pre-read system overrides (tests); otherwise read
            through a short DB session only when the master switch is on.
        wait_for_window: wait up to ``MAX_WINDOW_WAIT_SECONDS`` for the ring
            to cover the end of the window (doorbell rings skip this).
        peak, start, end: Protect detection timing (``datetime`` or epoch
            seconds), when known. See :func:`select_anchor`.
        apply_anchor_offset: shift a no-peak anchor forward by the resolved
            ``vlm_anchor_offset_seconds``. Doorbell rings pass False: the
            visitor is already at the door when the ring fires.
    """
    settings = settings if settings is not None else _app_settings()
    if not bool(getattr(settings, "PROTECT_STREAM_ENABLED", False)):
        return RingAttempt(reason="disabled")
    if camera is None or not getattr(camera, "id", None):
        return RingAttempt(reason="no_camera")

    began = time.monotonic()
    camera_id = str(camera.id)

    def _ms() -> int:
        return int((time.monotonic() - began) * 1000)

    try:
        effective = _resolve(camera, settings, system_overrides)
    except Exception as exc:  # noqa: BLE001 - never block the event on config
        return RingAttempt(reason=f"config_error:{type(exc).__name__}", extraction_ms=_ms())
    if not bool(getattr(effective, "ring_enabled", False)):
        return RingAttempt(reason="ring_disabled", extraction_ms=_ms(), effective=effective)

    try:
        if manager is None:
            from app.services.protect_stream_manager import get_protect_stream_manager

            manager = get_protect_stream_manager()
        ring = manager.get_ring(camera_id)
    except Exception as exc:  # noqa: BLE001
        return RingAttempt(reason=f"error:{type(exc).__name__}", extraction_ms=_ms(), effective=effective)
    if ring is None:
        return RingAttempt(reason="no_ring", extraction_ms=_ms(), effective=effective)

    max_frames = max(1, int(getattr(settings, "LOCAL_VLM_MAX_FRAMES", 8)))
    requested = max(1, min(int(getattr(effective, "vlm_frames", 1) or 1), max_frames))
    window = max(0.0, float(getattr(effective, "vlm_window_seconds", 1.0) or 0.0))
    max_side = int(getattr(effective, "frame_max_side", None) or getattr(settings, "VLM_FRAME_MAX_SIDE", 1280))
    offset = 0.0
    if apply_anchor_offset:
        offset = max(0.0, float(getattr(effective, "vlm_anchor_offset_seconds", 0.0) or 0.0))
    anchor_ts, anchor_source = select_anchor(
        event_ts=_epoch(anchor),
        peak=_optional_epoch(peak),
        start=_optional_epoch(start),
        end=_optional_epoch(end),
        window=window,
        offset=offset,
    )
    selected_ts = anchor_ts

    try:
        if wait_for_window:
            await _wait_for_window(
                ring,
                anchor_ts + window / 2.0,
                min(MAX_WINDOW_WAIT_SECONDS, offset + window / 2.0 + 0.5),
            )
        anchor_ts = clamp_anchor_to_ring(anchor_ts, window, ring.time_range())
        frames = await asyncio.wait_for(
            manager.extract_frames(
                camera_id,
                timestamp=anchor_ts,
                num_frames=requested,
                window_seconds=window,
                max_side=max_side,
            ),
            timeout=EXTRACT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return RingAttempt(reason="timeout", extraction_ms=_ms(), effective=effective, anchor_source=anchor_source)
    except Exception as exc:  # noqa: BLE001 - class name only, never the message
        return RingAttempt(
            reason=f"error:{type(exc).__name__}", extraction_ms=_ms(), effective=effective, anchor_source=anchor_source
        )

    frames = list(frames or [])[:max_frames]
    if not frames:
        return RingAttempt(reason="empty", extraction_ms=_ms(), effective=effective, anchor_source=anchor_source)
    frames.sort(key=lambda f: float(getattr(f, "timestamp", 0.0)))
    capture = RingCapture(
        frames=frames,
        key_index=key_frame_index(frames, anchor_ts),
        anchor_ts=anchor_ts,
        requested=requested,
        window_seconds=window,
        max_side=max_side,
        anchor_source=anchor_source,
        anchor_shift_seconds=round(anchor_ts - selected_ts, 3),
    )
    return RingAttempt(
        reason="hit", capture=capture, extraction_ms=_ms(), effective=effective, anchor_source=anchor_source
    )


def log_ring_attempt(attempt: RingAttempt, camera_id: Any, *, stored: bool) -> None:
    """Safe telemetry: source, counts, timing and a fixed reason code only."""
    if attempt.reason == "disabled":
        return  # master switch off: stay silent, legacy flow
    capture = attempt.capture
    source = FRAME_SOURCE_RING if (attempt.hit and stored) else FRAME_SOURCE_FALLBACK
    # A camera whose ring is simply off is the normal case; keep it quiet.
    level = logging.DEBUG if attempt.reason == "ring_disabled" else logging.INFO
    logger.log(
        level,
        "Protect event frames: source=%s frames=%d extraction_ms=%d reason=%s anchor=%s",
        source,
        capture.count if (capture and stored) else 0,
        attempt.extraction_ms,
        attempt.reason if stored or not attempt.hit else "keyframe_store_failed",
        attempt.anchor_source or "none",
        extra={
            "event_type": "protect_ring_frames",
            "camera_id": str(camera_id) if camera_id is not None else None,
            "frame_source": source,
            "frame_count": capture.count if (capture and stored) else 0,
            "frames_requested": capture.requested if capture else None,
            "extraction_ms": attempt.extraction_ms,
            "anchor_source": attempt.anchor_source,
            "anchor_shift_ms": int(capture.anchor_shift_seconds * 1000) if capture else None,
            "reason": attempt.reason if stored or not attempt.hit else "keyframe_store_failed",
        },
    )
