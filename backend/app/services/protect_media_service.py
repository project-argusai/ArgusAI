"""
ProtectMediaService

Responsible for retrieving the appropriate media (snapshot + optional motion clip)
for a qualifying Protect event.

Handles:
- Deciding whether a clip should be downloaded for an event
- Coordinating with SnapshotService and ClipService
- Returning a clean MediaBundle for the AI pipeline
- Cleanup of temporary media

Extracted from ProtectEventHandler during Phase 4 decomposition.

# Migrated to @singleton decorator as part of #450 (Lightweight DI Container).
"""

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple

from app.services.snapshot_service import get_snapshot_service, SnapshotResult
from app.services.clip_service import get_clip_service
from app.core.decorators import singleton

logger = logging.getLogger(__name__)


class MediaBundle:
    """Container for media needed by the AI pipeline for a Protect event."""
    def __init__(
        self,
        snapshot_result: Optional[SnapshotResult] = None,
        clip_path: Optional[Path] = None,
        fallback_reason: Optional[str] = None,
    ):
        self.snapshot_result = snapshot_result
        self.clip_path = clip_path
        self.fallback_reason = fallback_reason
        self.clip_plan = None
        self.anchor_source = "processing_snapshot"
        # #691 Phase 3 PR3: "ring" when the event image (and VLM frames) came
        # from the Protect ring, "fallback" when the ring was tried and missed,
        # None when the ring path is off (legacy flow).
        self.frame_source: Optional[str] = None
        self.ring_reason: Optional[str] = None
        self.ring_extraction_ms: Optional[int] = None

    @property
    def has_clip(self) -> bool:
        return self.clip_path is not None

    @property
    def has_snapshot(self) -> bool:
        return self.snapshot_result is not None


@singleton
class ProtectMediaService:
    """
    Service that owns snapshot + clip retrieval decisions and coordination for Protect events.
    """

    def __init__(self):
        pass

    async def get_media_for_event(
        self,
        controller_id: str,
        protect_camera_id: str,
        camera_id: str,
        camera_name: str,
        event_id: str,
        event_timestamp: datetime,
        is_doorbell_ring: bool = False,
        analysis_mode: Optional[str] = None,
        detection: Optional[object] = None,
        anchor_jpeg: Optional[bytes] = None,
        camera: Optional[object] = None,
    ) -> MediaBundle:
        """
        Retrieve the best available media for AI analysis of this event.

        Strategy:
        - Always retrieve a snapshot (needed for thumbnail + fallback)
        - Download a motion clip ONLY when the camera's configured analysis_mode
          needs one (``multi_frame`` or ``video_native``). ``single_frame`` cameras
          skip the clip entirely to avoid the bandwidth/latency cost of a clip the
          pipeline will never use. An unset mode defaults to ``multi_frame``.
        - Return a MediaBundle the AI pipeline can use

        When ``camera`` is given, ``PROTECT_STREAM_ENABLED`` is on and the
        camera's ring resolves enabled (#691 Phase 3 PR3), the detection-time
        frames come from the High-channel ring first: the key frame becomes
        the stored event image (<= VLM_FRAME_MAX_SIDE) and all extracted
        frames ride along for the VLM. Any ring miss falls through to the
        exact existing thumbnail/snapshot flow below.
        """
        bundle = MediaBundle()
        from app.services.event_sampling import DetectionTiming, plan_clip_window

        timing = DetectionTiming(
            start=getattr(detection, "start", None) if detection else None,
            end=getattr(detection, "end", None) if detection else None,
            peak=getattr(detection, "peak", None) if detection else None,
            anchor=event_timestamp,
        )
        bundle.clip_plan = plan_clip_window(timing)

        if camera is not None:
            await self._try_ring_frames(
                bundle,
                camera,
                camera_id,
                camera_name,
                timing.peak or timing.start or event_timestamp,
                wait_for_window=not is_doorbell_ring,
                timing=timing,
                apply_anchor_offset=not is_doorbell_ring,
            )

        # Prefer Protect's detection-time thumbnail. A live snapshot is the fallback.
        if bundle.snapshot_result is None and anchor_jpeg:
            anchor_time = timing.peak or timing.start or event_timestamp
            try:
                snapshot_service = get_snapshot_service()
                bundle.snapshot_result = await snapshot_service.process_provided_jpeg(
                    image_bytes=anchor_jpeg,
                    camera_id=camera_id,
                    camera_name=camera_name,
                    timestamp=anchor_time,
                )
            except Exception as exc:
                logger.warning(
                    "Detection thumbnail could not be processed for camera '%s': %s",
                    camera_name,
                    type(exc).__name__,
                )
                bundle.snapshot_result = None
            if bundle.snapshot_result is not None:
                bundle.anchor_source = "protect_thumbnail"
            else:
                logger.warning(
                    "Protect detection thumbnail unavailable for camera '%s'; using a snapshot taken at processing time",
                    camera_name,
                    extra={"event_type": "protect_anchor_fallback"},
                )

        if bundle.snapshot_result is None:
            bundle.snapshot_result = await self._retrieve_snapshot(
                controller_id, protect_camera_id, camera_id, camera_name, "motion"
            )

        if not bundle.snapshot_result:
            bundle.fallback_reason = "snapshot_retrieval_failed"
            return bundle

        # The configured mode is authoritative for clip retrieval. A clip is only
        # useful for multi_frame (frames extracted from it) and video_native (sent
        # whole). single_frame never needs one. Default unset -> multi_frame.
        effective_mode = analysis_mode or "multi_frame"
        should_attempt_clip = effective_mode in ("multi_frame", "video_native")
        if (
            should_attempt_clip
            and effective_mode == "multi_frame"
            and len(getattr(bundle.snapshot_result, "ring_frames", None) or []) >= 2
        ):
            # The ring already supplied the multi-frame set at detection
            # time; a clip would only be downloaded and thrown away.
            should_attempt_clip = False

        if should_attempt_clip:
            clip_path, clip_fallback = await self._download_clip(
                controller_id,
                protect_camera_id,
                camera_id,
                camera_name,
                event_id,
                event_timestamp,
                clip_start=bundle.clip_plan.start,
                clip_end=bundle.clip_plan.end,
            )
            bundle.clip_path = clip_path
            if clip_fallback:
                bundle.fallback_reason = clip_fallback

        return bundle

    async def _try_ring_frames(
        self,
        bundle: MediaBundle,
        camera: object,
        camera_id: str,
        camera_name: str,
        anchor_time: datetime,
        wait_for_window: bool = True,
        timing: Optional[object] = None,
        apply_anchor_offset: bool = True,
    ) -> None:
        """Fill ``bundle.snapshot_result`` from the ring when possible. Never
        raises; leaves the bundle untouched on any miss."""
        try:
            from app.services.protect_ring_frames import (
                FRAME_SOURCE_FALLBACK,
                FRAME_SOURCE_RING,
                capture_event_frames,
                log_ring_attempt,
            )

            attempt = await capture_event_frames(
                camera,
                getattr(timing, "anchor", None) or anchor_time,
                wait_for_window=wait_for_window,
                peak=getattr(timing, "peak", None),
                start=getattr(timing, "start", None),
                end=getattr(timing, "end", None),
                apply_anchor_offset=apply_anchor_offset,
            )
            if attempt.reason == "disabled":
                return  # master switch off: legacy flow, no telemetry
            bundle.ring_reason = attempt.reason
            bundle.ring_extraction_ms = attempt.extraction_ms
            stored = None
            if attempt.hit:
                capture = attempt.capture
                stored = await get_snapshot_service().process_ring_frames(
                    capture.frames,
                    capture.key_index,
                    camera_id=camera_id,
                    camera_name=camera_name,
                    timestamp=anchor_time,
                    max_side=capture.max_side,
                )
            if stored is not None:
                bundle.snapshot_result = stored
                bundle.anchor_source = "protect_ring"
                bundle.frame_source = FRAME_SOURCE_RING
            else:
                bundle.frame_source = FRAME_SOURCE_FALLBACK
            log_ring_attempt(attempt, camera_id, stored=stored is not None)
        except Exception as exc:  # noqa: BLE001 - the ring must never break an event
            bundle.frame_source = "fallback"
            bundle.ring_reason = f"error:{type(exc).__name__}"
            logger.warning(
                "Ring frame capture failed for camera '%s'; using the snapshot flow",
                camera_name,
                extra={"event_type": "protect_ring_frames_error", "error_type": type(exc).__name__},
            )

    async def _retrieve_snapshot(
        self,
        controller_id: str,
        protect_camera_id: str,
        camera_id: str,
        camera_name: str,
        event_type: str,
    ) -> Optional[SnapshotResult]:
        try:
            snapshot_service = get_snapshot_service()
            result = await snapshot_service.get_snapshot(
                controller_id=controller_id,
                protect_camera_id=protect_camera_id,
                camera_id=camera_id,
                camera_name=camera_name,
                # MUST be UTC: this becomes Event.timestamp. datetime.now() is
                # local (server is US/Central), which stored event timestamps 5h
                # off from the UTC convention used everywhere else (created_at,
                # RTSP/USB events), causing the timezone display discrepancy.
                timestamp=datetime.now(timezone.utc),
            )
            return result
        except Exception as e:
            logger.warning(f"Snapshot retrieval failed for camera '{camera_name}': {e}")
            return None

    async def _download_clip(
        self,
        controller_id: str,
        protect_camera_id: str,
        camera_id: str,
        camera_name: str,
        event_id: str,
        event_timestamp: datetime,
        clip_start: Optional[datetime] = None,
        clip_end: Optional[datetime] = None,
    ) -> Tuple[Optional[Path], Optional[str]]:
        try:
            clip_service = get_clip_service()

            # Default matches the historical fixed window when the caller has
            # no smart-detect plan. A plan passes the event-aligned bounds.
            if clip_start is None or clip_end is None:
                clip_start = event_timestamp - timedelta(seconds=15)
                clip_end = event_timestamp + timedelta(seconds=15)

            # NOTE: keyword names MUST match ClipService.download_clip's signature
            # (controller_id, camera_id, event_start, event_end, event_id) where
            # `camera_id` is the *native Protect* camera id. A prior refactor used
            # protect_camera_id/start_time/end_time here, which raised TypeError on
            # EVERY call — silently swallowed below — so clip_path was always None
            # and the pipeline fell back to single-frame for every event.
            clip_path = await clip_service.download_clip(
                controller_id=controller_id,
                camera_id=protect_camera_id,
                event_start=clip_start,
                event_end=clip_end,
                event_id=event_id,
            )

            if clip_path:
                return clip_path, None
            else:
                return None, "clip_download_failed"

        except TypeError as e:
            # A signature/programming error is NOT a transient clip failure. Surface
            # it loudly (with traceback) so it can never again hide as a routine
            # warning and silently disable multi-frame analysis.
            logger.error(
                f"Clip download call error for camera '{camera_name}' (likely a code/"
                f"signature bug, not a transient failure): {e}",
                exc_info=True,
            )
            return None, "clip_download_exception"
        except Exception as e:
            logger.warning(f"Clip download failed for camera '{camera_name}': {e}")
            return None, "clip_download_exception"

    def cleanup_clip(self, event_id: str) -> bool:
        """Best-effort cleanup of a downloaded clip."""
        try:
            clip_service = get_clip_service()
            return clip_service.cleanup_clip(event_id)
        except Exception as e:
            logger.warning(f"Clip cleanup failed for event {event_id}: {e}")
            return False


# Backward compatible getter (delegates to @singleton decorator)
def get_protect_media_service() -> "ProtectMediaService":
    return ProtectMediaService()


def reset_protect_media_service() -> None:
    ProtectMediaService._reset_instance()