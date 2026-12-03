"""Detection-time frames from the Protect High-channel ring (#691 Phase 3 PR3).

On a Protect event the media service asks :func:`capture_event_frames` for
``vlm_frames`` frames over ``vlm_window_seconds`` around the event time, at
``<= VLM_FRAME_MAX_SIDE``. Any miss (master switch off, ring off for the
camera, no live ring, empty window, decode error, timeout) returns an attempt
with no capture and a short reason code, and the caller keeps the existing
snapshot/clip flow unchanged.

Nothing here is timer-driven: it only runs for a Protect event. The ring is
read, never written, and no stream URL or token is ever touched or logged.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, List, Optional

logger = logging.getLogger(__name__)

FRAME_SOURCE_RING = "ring"
FRAME_SOURCE_FALLBACK = "fallback"

# Longest we wait for the ring to receive packets past the end of the
# requested window (the event usually arrives at detection time, so the
# second half of the window is still in the future).
MAX_WINDOW_WAIT_SECONDS = 3.0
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
) -> RingAttempt:
    """Try to take this event's frames from the camera's ring. Never raises.

    Args:
        camera: the ``Camera`` row (its ``stream_config`` is resolved).
        anchor: detection time (aware/naive-UTC ``datetime`` or epoch seconds).
        settings: ``Settings``; defaults to the app-wide one.
        manager: ``ProtectStreamManager``; defaults to the singleton. Only
            consulted when the master switch is on and the camera's ring
            resolves enabled.
        system_overrides: pre-read system overrides (tests); otherwise read
            through a short DB session only when the master switch is on.
        wait_for_window: wait up to ``MAX_WINDOW_WAIT_SECONDS`` for the ring
            to cover the end of the window (doorbell rings skip this).
    """
    settings = settings if settings is not None else _app_settings()
    if not bool(getattr(settings, "PROTECT_STREAM_ENABLED", False)):
        return RingAttempt(reason="disabled")
    if camera is None or not getattr(camera, "id", None):
        return RingAttempt(reason="no_camera")

    start = time.monotonic()
    camera_id = str(camera.id)

    def _ms() -> int:
        return int((time.monotonic() - start) * 1000)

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
    anchor_ts = _epoch(anchor)

    try:
        if wait_for_window:
            await _wait_for_window(ring, anchor_ts + window / 2.0, min(MAX_WINDOW_WAIT_SECONDS, window / 2.0 + 0.5))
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
        return RingAttempt(reason="timeout", extraction_ms=_ms(), effective=effective)
    except Exception as exc:  # noqa: BLE001 - class name only, never the message
        return RingAttempt(reason=f"error:{type(exc).__name__}", extraction_ms=_ms(), effective=effective)

    frames = list(frames or [])[:max_frames]
    if not frames:
        return RingAttempt(reason="empty", extraction_ms=_ms(), effective=effective)
    frames.sort(key=lambda f: float(getattr(f, "timestamp", 0.0)))
    capture = RingCapture(
        frames=frames,
        key_index=key_frame_index(frames, anchor_ts),
        anchor_ts=anchor_ts,
        requested=requested,
        window_seconds=window,
        max_side=max_side,
    )
    return RingAttempt(reason="hit", capture=capture, extraction_ms=_ms(), effective=effective)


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
        "Protect event frames: source=%s frames=%d extraction_ms=%d reason=%s",
        source,
        capture.count if (capture and stored) else 0,
        attempt.extraction_ms,
        attempt.reason if stored or not attempt.hit else "keyframe_store_failed",
        extra={
            "event_type": "protect_ring_frames",
            "camera_id": str(camera_id) if camera_id is not None else None,
            "frame_source": source,
            "frame_count": capture.count if (capture and stored) else 0,
            "frames_requested": capture.requested if capture else None,
            "extraction_ms": attempt.extraction_ms,
            "reason": attempt.reason if stored or not attempt.hit else "keyframe_store_failed",
        },
    )
