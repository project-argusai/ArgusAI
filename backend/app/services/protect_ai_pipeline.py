"""
ProtectAIPipeline

Handles the AI analysis submission for qualifying Protect events.

Responsibilities:
- Snapshot → AI description (with full fallback chain: video_native → multi_frame → single_frame)
- Tracking analysis mode, frame count, fallback reasons
- Integration with VisionAnalysisOrchestrator
- Context-enhanced prompts (MCP)

Extracted from ProtectEventHandler during Phase 4 decomposition.

# Migrated to @singleton decorator as part of #450 (Lightweight DI Container).
"""

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Any, TYPE_CHECKING

from app.services.snapshot_service import SnapshotResult
from app.models.camera import Camera
from app.core.decorators import singleton

if TYPE_CHECKING:
    from app.services.ai_service import AIResult

logger = logging.getLogger(__name__)


@singleton
class ProtectAIPipeline:
    """
    Service responsible for running AI analysis on Protect event snapshots/clips.

    This class owns the complex fallback logic so ProtectEventHandler can stay focused
    on event flow coordination.
    """

    def __init__(self):
        self._last_analysis_mode: Optional[str] = None
        self._last_requested_mode: Optional[str] = None
        self._last_frame_count: Optional[int] = None
        self._last_fallback_reason: Optional[str] = None
        self._last_audio_transcription: Optional[str] = None
        self._last_extracted_frames: List[bytes] = []
        self._last_frame_timestamps: List[float] = []
        self._last_context_bundle = None
        self._last_subject_crop_count = 0
        self._last_frame_source: Optional[str] = None

    async def submit_snapshot_for_analysis(
        self,
        snapshot_result: SnapshotResult,
        camera: Camera,
        event_type: str,
        is_doorbell_ring: bool = False,
        clip_path: Optional[Path] = None,
        detection: Optional[Any] = None,
        clip_plan: Optional[Any] = None,
    ) -> Optional["AIResult"]:
        """
        Submit a Protect snapshot (and optional clip) to the AI pipeline.

        Implements the full fallback chain and tracking. When a usable local
        answer was escalated to the cloud (vehicle with no make, #755) and the
        cloud chain does not succeed, the local answer is kept.
        """
        escalation: dict = {}
        result = await self._submit_snapshot(
            snapshot_result,
            camera,
            event_type,
            is_doorbell_ring=is_doorbell_ring,
            clip_path=clip_path,
            detection=detection,
            clip_plan=clip_plan,
            escalation=escalation,
        )
        local_result = escalation.get("local_result")
        if local_result is None:
            return result
        if result is not None and result.success:
            _carry_frame_condition(local_result, result)
            return result
        logger.info(
            "Vehicle make escalation got no cloud answer; keeping the local description",
            extra={"event_type": "local_primary_vehicle_make_escalation_failed"},
        )
        self._restore_event_state(escalation.get("bundle"))
        self._mark_local_primary(escalation.get("local_frames") or 1)
        self._last_frame_source = escalation.get("frame_source")
        self._last_fallback_reason = f"{escalation.get('reason') or 'local_primary:vehicle_no_make'};cloud_failed"
        return local_result

    async def _submit_snapshot(
        self,
        snapshot_result: SnapshotResult,
        camera: Camera,
        event_type: str,
        is_doorbell_ring: bool = False,
        clip_path: Optional[Path] = None,
        detection: Optional[Any] = None,
        clip_plan: Optional[Any] = None,
        escalation: Optional[dict] = None,
    ) -> Optional["AIResult"]:
        """The fallback chain behind ``submit_snapshot_for_analysis``."""
        # Reset tracking state for this event
        self._last_analysis_mode = None
        self._last_requested_mode = None
        self._last_frame_count = None
        self._last_fallback_reason = None
        self._last_audio_transcription = None
        self._last_extracted_frames = []
        self._last_frame_timestamps = []
        self._last_context_bundle = None
        self._last_subject_crop_count = 0
        self._last_frame_source = getattr(snapshot_result, "frame_source", None)

        # Lazy import to avoid circular dependency
        from app.services.vision_analysis_orchestrator import get_vision_analysis_orchestrator
        from app.services.ai_service import ai_service
        from app.core.database import get_db_session
        from app.services.pre_ai_context_service import get_pre_ai_context_service

        try:
            # Ensure AI keys are loaded and gather shared pre-AI context
            event_timestamp = snapshot_result.timestamp
            custom_prompt = None
            local_timestamp = event_timestamp.isoformat() if event_timestamp else datetime.now(timezone.utc).isoformat()
            with get_db_session() as db:
                await ai_service.load_api_keys_from_db(db)
                try:
                    extra_ring_frames = [
                        f for f in (getattr(snapshot_result, "ring_frames", None) or []) if f
                    ]
                    context_bundle = await get_pre_ai_context_service().gather(
                        db=db,
                        camera_id=camera.id,
                        camera_name=camera.name,
                        event_time=event_timestamp or datetime.now(timezone.utc),
                        detected_objects=[event_type] if event_type else None,
                        thumbnail_base64=snapshot_result.image_base64,
                        event_type=event_type,
                        is_doorbell_ring=is_doorbell_ring,
                        extra_frames=extra_ring_frames if len(extra_ring_frames) > 1 else None,
                    )
                    self._last_context_bundle = context_bundle
                    custom_prompt = context_bundle.custom_prompt
                    if context_bundle.local_timestamp:
                        local_timestamp = context_bundle.local_timestamp
                except Exception as ctx_err:
                    logger.warning(
                        f"Pre-AI context failed for camera '{camera.name}' (continuing): {ctx_err}",
                        extra={"camera_id": camera.id, "error": str(ctx_err)},
                    )

            # === Local-first (AI_PRIMARY=local, #691) ===
            # The local model answers first. Cloud runs below only when the
            # local answer is unusable and the daily cloud cap has room.
            from app.services.local_first import LocalFirstConfig

            local_first = LocalFirstConfig.from_settings()
            cloud_is_fallback = False
            # Detection-time ring frames (#691 Phase 3 PR3). Empty unless the
            # ring supplied 2+ frames and the camera is not single_frame.
            ring_frames = ring_vlm_frames(snapshot_result, camera)
            own_frame_source = self._last_frame_source
            if local_first.enabled:
                # This singleton keeps per-event state, and the local wait can
                # be long while other events run. Restore this event's state
                # after the await so the handler reads its own context.
                own_bundle = self._last_context_bundle
                local_result, problem = await self._try_local_primary(
                    snapshot_result, camera, event_type, local_timestamp, custom_prompt, local_first,
                    ring_frames=ring_frames,
                )
                self._restore_event_state(own_bundle)
                self._last_frame_source = own_frame_source
                local_frames = len(ring_frames) if ring_frames else 1
                from app.services.local_first import (
                    get_cloud_fallback_budget,
                    should_escalate_night_vehicle,
                    should_escalate_vehicle_make,
                )

                budget = get_cloud_fallback_budget(local_first.daily_cloud_cap)
                no_make = problem is None and should_escalate_vehicle_make(
                    local_result, event_type, local_first
                )
                night_unidentified = (
                    problem is None
                    and not no_make
                    and should_escalate_night_vehicle(local_result, event_type, local_first)
                )
                escalate_reason = "vehicle_no_make" if no_make else "night_vehicle_unidentified"
                if no_make or night_unidentified:
                    # The local model described a vehicle without its make, so
                    # the make-based entity linking (#679) has nothing to use.
                    # Ask the cloud chain once, within the daily cap (#755).
                    if budget.try_acquire():
                        logger.info(
                            "Local answer needs cloud for vehicle ID (%s); escalating (%s/%s today)",
                            escalate_reason,
                            budget.used,
                            budget.cap,
                            extra={
                                "event_type": "local_primary_vehicle_make_escalation",
                                "camera_id": getattr(camera, "id", None),
                            },
                        )
                        if escalation is not None:
                            escalation["local_result"] = local_result
                            escalation["bundle"] = own_bundle
                            escalation["reason"] = f"local_primary:{escalate_reason}"
                            escalation["local_frames"] = local_frames
                            escalation["frame_source"] = own_frame_source
                        self._last_fallback_reason = f"local_primary:{escalate_reason}"
                        cloud_is_fallback = True
                    else:
                        logger.info(
                            "Local answer needs cloud for vehicle ID (%s); daily cloud cap (%s) reached, keeping it",
                            escalate_reason,
                            budget.cap,
                            extra={"event_type": "local_primary_vehicle_make_cap_reached"},
                        )
                        self._last_fallback_reason = f"local_primary:{escalate_reason};cloud_cap_reached"
                        self._mark_local_primary(local_frames)
                        return local_result
                elif problem is None:
                    self._mark_local_primary(local_frames)
                    return local_result
            if local_first.enabled and problem is not None:
                if not budget.try_acquire():
                    logger.warning(
                        "Local answer unusable (%s) and the daily cloud fallback cap (%s) is reached",
                        problem,
                        budget.cap,
                        extra={"event_type": "local_primary_cloud_cap_reached", "reason": problem},
                    )
                    self._mark_local_primary(local_frames)
                    self._last_fallback_reason = f"local_primary:{problem};cloud_cap_reached"
                    if problem == "low_confidence":
                        return local_result  # stored and flagged low confidence
                    return _local_failure(problem)
                logger.info(
                    "Local answer unusable (%s); using cloud fallback (%s/%s today)",
                    problem,
                    budget.used,
                    budget.cap,
                    extra={"event_type": "local_primary_cloud_fallback", "reason": problem},
                )
                self._last_fallback_reason = f"local_primary:{problem}"
                cloud_is_fallback = True

            # The camera's configured analysis_mode is AUTHORITATIVE. The pipeline is
            # NOT opportunistic: it does not silently upgrade a single_frame camera to
            # multi_frame just because a clip happens to be present, nor escalate a
            # multi_frame camera to video_native just because Gemini is available.
            # An unset/blank mode defaults to multi_frame (the project default for
            # balanced quality/cost on clip-capable cameras).
            requested_mode = (getattr(camera, "analysis_mode", None) or "multi_frame")
            self._last_requested_mode = requested_mode

            logger.info(
                f"Submitting snapshot for AI analysis "
                f"(camera={camera.name}, type={event_type}, requested_mode={requested_mode})",
                extra={
                    "event_type": "protect_ai_submission",
                    "requested_mode": requested_mode,
                    "clip_available": clip_path is not None,
                    "frame_source": self._last_frame_source or "snapshot",
                    "ring_frame_count": len(ring_frames),
                }
            )

            # === Video Native path (only when explicitly configured) ===
            if requested_mode == "video_native" and clip_path:
                try:
                    video_result = await self._try_video_native_analysis(
                        clip_path, camera, event_type, is_doorbell_ring
                    )
                    if video_result:
                        self._last_analysis_mode = "video_native"
                        self._last_frame_count = None  # Video native uses the full clip
                        logger.info(
                            f"Video native analysis successful for camera '{camera.name}'",
                            extra={"event_type": "protect_ai_video_native_success"}
                        )
                        return video_result
                    self._last_fallback_reason = self._last_fallback_reason or "video_native_failed"
                    logger.warning(
                        "Gemini native video did not succeed for camera '%s'; falling back to multi-frame",
                        camera.name,
                        extra={"event_type": "video_native_fallback"},
                    )
                except Exception as e:
                    self._last_fallback_reason = f"video_native_failed:{type(e).__name__}"
                    logger.warning(
                        "Video native analysis failed for camera '%s', falling back: %s",
                        camera.name,
                        type(e).__name__,
                    )

            # === Multi-frame path (for multi_frame OR as the documented fallback
            #     step for a configured video_native camera) ===
            if requested_mode in ("multi_frame", "video_native") and (clip_path or ring_frames):
                try:
                    if ring_frames:
                        # Detection-time High-channel frames from the ring
                        # (#691 Phase 3 PR3) instead of frames from a clip.
                        frames = list(ring_frames)
                        timestamps = list(getattr(snapshot_result, "ring_frame_offsets", None) or [])
                        self._last_subject_crop_count = 0
                    else:
                        frames, timestamps = await self._extract_frames_from_clip(
                            clip_path, camera, detection=detection, clip_plan=clip_plan
                        )
                    if frames:
                        # event_type is Protect's unverified smart-detect label.
                        # It is not passed as a confirmed object list.
                        ai_result = await get_vision_analysis_orchestrator().analyze_images(
                            images=frames,  # List[bytes] or List[np.ndarray] depending on orchestrator signature
                            camera_name=camera.name,
                            timestamp=local_timestamp,
                            detected_objects=None,
                            custom_prompt=custom_prompt,
                            camera_id=camera.id,
                            subject_crop_count=self._last_subject_crop_count,
                        )
                        self._last_analysis_mode = "multi_frame"
                        self._last_frame_count = len(frames)
                        self._last_extracted_frames = frames
                        self._last_frame_timestamps = timestamps or []

                        # analyze_images returns a result even when every provider
                        # fails or the SLA aborts the chain. Only a successful
                        # result is a successful analysis.
                        if ai_result and ai_result.success:
                            logger.info(
                                f"Multi-frame analysis successful for camera '{camera.name}' ({len(frames)} frames)",
                                extra={
                                    "event_type": "protect_ai_multi_frame_success",
                                    "frame_source": "ring" if ring_frames else "clip",
                                    "frame_count": len(frames),
                                }
                            )
                        else:
                            from app.services.ai_provider_order import (
                                analysis_failure_log_detail,
                            )

                            logger.warning(
                                "Multi-frame analysis failed for camera '%s' (%s frames): %s",
                                camera.name,
                                len(frames),
                                analysis_failure_log_detail(
                                    getattr(ai_result, "error", None)
                                ),
                                extra={"event_type": "protect_ai_multi_frame_failed"},
                            )
                        return ai_result
                except Exception as e:
                    self._last_fallback_reason = f"multi_frame_failed:{str(e)}"
                    logger.warning(f"Multi-frame analysis failed for camera '{camera.name}', falling back to single frame: {e}")

            # === Single-frame path ===
            # Reached when the camera is configured single_frame, when no clip is
            # available, or after a clip/extraction failure degraded the requested
            # mode. Record WHY when we degraded below the requested mode so the
            # silent-fallback can be observed per-event rather than only in logs.
            if requested_mode != "single_frame" and self._last_fallback_reason is None:
                self._last_fallback_reason = (
                    f"{requested_mode}_unavailable:no_clip"
                    if not clip_path
                    else f"{requested_mode}_unavailable:no_frames"
                )
            import base64
            import numpy as np
            from PIL import Image
            import io

            image_data = base64.b64decode(snapshot_result.image_base64)
            pil_image = Image.open(io.BytesIO(image_data)).convert('RGB')
            frame = np.array(pil_image)[:, :, ::-1]  # RGB to BGR

            ai_result = await get_vision_analysis_orchestrator().analyze_image(
                frame=frame,
                camera_name=camera.name,
                timestamp=local_timestamp,
                detected_objects=None,
                custom_prompt=custom_prompt,
                camera_id=camera.id,
                extended_budget=cloud_is_fallback,
            )

            self._last_analysis_mode = "single_frame"
            self._last_frame_count = 1
            self._last_fallback_reason = self._last_fallback_reason or None

            if not ai_result or not ai_result.success:
                from app.services.ai_provider_order import analysis_failure_log_detail

                logger.warning(
                    "Single-frame analysis failed for camera '%s': %s",
                    camera.name,
                    analysis_failure_log_detail(getattr(ai_result, "error", None))
                    if ai_result
                    else "no_result",
                    extra={"event_type": "protect_ai_single_frame_failed"},
                )

            return ai_result

        except Exception as e:
            logger.error(f"AI pipeline submission failed: {e}")
            self._last_fallback_reason = f"exception:{str(e)}"
            return None

    async def _extract_frames_from_clip(
        self,
        clip_path: Path,
        camera: Camera,
        detection: Optional[Any] = None,
        clip_plan: Optional[Any] = None,
    ) -> tuple[List[bytes], List[float]]:
        """
        Extract key frames from a Protect motion clip.

        Returns (frames_as_bytes, timestamps). Crop count is stored on
        ``_last_subject_crop_count``.

        With no smart-detect timing and no subject box this keeps the historical
        extractor call (count, strategy, offset). Timing or a box switches to
        event-aligned samples and optional crops inside the same image budget.
        """
        try:
            from app.services.event_frame_assembly import assemble_event_frames
            from app.services.event_sampling import choose_subject_box
            from app.services.settings_service import SettingsService
            from app.core.database import get_db_session

            with get_db_session() as db:
                frame_cfg = SettingsService(db).get_frame_extraction_config()

            timing_source = getattr(clip_plan, "source", None) or "fallback"
            has_timing = timing_source == "smart_detect" or (
                detection is not None and getattr(detection, "has_timing", lambda: False)()
            )
            # Prefer Protect smart-detect boxes. When none exist,
            # assemble_event_frames runs local vehicle/face detectors once.
            protect_boxes = list(getattr(detection, "boxes", None) or []) if detection is not None else []
            box = choose_subject_box(protect_boxes, [])

            assembly = await assemble_event_frames(
                clip_path,
                frame_cfg=frame_cfg,
                detection=detection,
                clip_duration_s=getattr(clip_plan, "duration_s", None),
                detection_start_s=getattr(clip_plan, "detection_start_s", None),
                detection_end_s=getattr(clip_plan, "detection_end_s", None),
                peak_s=getattr(clip_plan, "peak_s", None),
                timing_source="smart_detect" if has_timing else "fallback",
                box=box,
            )
            self._last_subject_crop_count = assembly.crop_count
            return assembly.images, assembly.timestamps

        except Exception as e:
            logger.warning(f"Frame extraction failed for clip {clip_path}: {e}")
            return [], []

    def _restore_event_state(self, bundle: Any) -> None:
        """Reset per-event tracking to this event after a long await."""
        self._last_analysis_mode = None
        self._last_requested_mode = None
        self._last_frame_count = None
        self._last_fallback_reason = None
        self._last_audio_transcription = None
        self._last_extracted_frames = []
        self._last_frame_timestamps = []
        self._last_context_bundle = bundle
        self._last_subject_crop_count = 0

    def _mark_local_primary(self, frame_count: int) -> None:
        """Tracking for an answer kept from the local-first call."""
        frame_count = max(1, int(frame_count or 1))
        self._last_analysis_mode = "multi_frame" if frame_count > 1 else "single_frame"
        self._last_requested_mode = "local_primary"
        self._last_frame_count = frame_count

    async def _try_local_primary(
        self,
        snapshot_result: SnapshotResult,
        camera: Camera,
        event_type: Optional[str],
        local_timestamp: Optional[str],
        custom_prompt: Optional[str],
        config: Any,
        ring_frames: Optional[List[bytes]] = None,
    ):
        """Ask the local model first. Returns (result or None, problem or None).

        With 2+ ``ring_frames`` the local model gets all of them in one
        multi-image request; otherwise the single snapshot as before."""
        from app.services.local_first import local_answer_problem
        from app.services.local_vlm_fallback import (
            RedescribeJob,
            get_local_vlm_fallback_service,
        )

        service = get_local_vlm_fallback_service()
        job = RedescribeJob(
            event_id="live",
            image_base64=getattr(snapshot_result, "image_base64", None) or "",
            camera_id=getattr(camera, "id", None),
            camera_name=getattr(camera, "name", "") or "",
            event_type=event_type,
            local_timestamp=local_timestamp,
            custom_prompt=custom_prompt,
            images_base64=frames_to_base64(ring_frames) if ring_frames else [],
        )
        outcome = await service.describe_now(job, config.max_wait_ms / 1000.0)
        if outcome.result is None:
            problem = "busy" if outcome.reason == "busy" else f"local_{outcome.reason}".split(":")[0]
        else:
            problem = local_answer_problem(outcome.result, config.min_confidence)
        logger.info(
            "Local-first analysis for camera '%s': %s (waited %.1fs)",
            getattr(camera, "name", ""),
            problem or "ok",
            outcome.waited_s,
            extra={
                "event_type": "local_primary_result",
                "outcome": problem or "ok",
                "waited_ms": int(outcome.waited_s * 1000),
                "elapsed_ms": getattr(outcome.result, "response_time_ms", None),
            },
        )
        return outcome.result, problem

    async def _try_video_native_analysis(
        self,
        clip_path: Path,
        camera: Camera,
        event_type: str,
        is_doorbell_ring: bool = False,
    ) -> Optional["AIResult"]:
        """
        Attempt native video analysis (currently only Gemini supports this well).

        Returns AIResult on success, None if the provider doesn't support it or it fails
        (so the caller can fall back to multi-frame/single-frame).
        """
        # Find a video-capable provider (Gemini preferred)
        gemini_provider = None
        for provider_enum, provider in self._get_providers().items():
            if provider_enum.value == "gemini" and hasattr(provider, "describe_video"):
                gemini_provider = provider
                break

        if not gemini_provider:
            # No native video provider available → let caller fall back
            return None

        try:
            bundle = self._last_context_bundle
            fps = 3
            try:
                from app.services.settings_service import SettingsService
                from app.core.database import get_db_session
                with get_db_session() as db:
                    fps = SettingsService(db).get_frame_extraction_config()["gemini_native_video_fps"]
            except Exception as cfg_exc:
                logger.warning(
                    "Gemini video fps setting unreadable; using default 3: %s",
                    type(cfg_exc).__name__,
                )
            result = await gemini_provider.describe_video(
                video_path=clip_path,
                camera_name=camera.name,
                timestamp=(
                    getattr(bundle, "local_timestamp", None)
                    or datetime.now(timezone.utc).isoformat()
                ),
                detected_objects=None,
                custom_prompt=getattr(bundle, "custom_prompt", None),
                fps=fps,
            )

            if result and result.success:
                return result

            return None

        except Exception as exc:
            logger.warning(
                "Gemini native video analysis failed: %s",
                type(exc).__name__,
                extra={"event_type": "gemini_native_video_failed"},
            )
            return None

    def _get_providers(self):
        """Helper to access configured providers (will be improved when we inject them properly)."""
        # Temporary: get from the global AI service until we improve dependency injection
        from app.services.ai_service import ai_service
        return ai_service.providers if hasattr(ai_service, "providers") else {}

    # Accessors for the tracking state (used by event storage)
    @property
    def last_analysis_mode(self) -> Optional[str]:
        return self._last_analysis_mode

    @property
    def last_requested_mode(self) -> Optional[str]:
        """The mode the camera was configured for, before any fallback."""
        return self._last_requested_mode

    @property
    def last_frame_count(self) -> Optional[int]:
        return self._last_frame_count

    @property
    def last_frame_source(self) -> Optional[str]:
        """"ring" when this event's image came from the Protect ring."""
        return self._last_frame_source

    @property
    def last_fallback_reason(self) -> Optional[str]:
        return self._last_fallback_reason

    @property
    def last_audio_transcription(self) -> Optional[str]:
        return self._last_audio_transcription

    @property
    def last_context_bundle(self):
        return self._last_context_bundle


# Backward compatible getter (delegates to @singleton decorator)
def get_protect_ai_pipeline() -> "ProtectAIPipeline":
    return ProtectAIPipeline()


def reset_protect_ai_pipeline() -> None:
    ProtectAIPipeline._reset_instance()


def ring_vlm_frames(snapshot_result: Any, camera: Any) -> List[bytes]:
    """Ring frames to send to the VLM for this event (#691 Phase 3 PR3).

    Empty (the existing snapshot/clip flow applies) unless the event image
    came from the ring with 2+ frames and the camera's analysis_mode is not
    ``single_frame`` (a single_frame camera gets the key frame only). Capped
    at ``LOCAL_VLM_MAX_FRAMES``.
    """
    if getattr(snapshot_result, "frame_source", None) != "ring":
        return []
    frames = [f for f in (getattr(snapshot_result, "ring_frames", None) or []) if f]
    if len(frames) < 2:
        return []
    if (getattr(camera, "analysis_mode", None) or "multi_frame") == "single_frame":
        return []
    from app.core.config import settings

    cap = max(1, int(getattr(settings, "LOCAL_VLM_MAX_FRAMES", 8)))
    frames = frames[:cap]
    return frames if len(frames) >= 2 else []


def frames_to_base64(frames: List[bytes]) -> List[str]:
    import base64

    return [base64.b64encode(f).decode("utf-8") for f in frames]


def _local_failure(problem: str) -> "AIResult":
    """Failed result for a local-first event that gets no cloud fallback."""
    from app.services.ai_types import AIResult as _AIResult

    return _AIResult(
        description="",
        confidence=0,
        objects_detected=[],
        provider="local",
        tokens_used=0,
        response_time_ms=0,
        cost_estimate=0.0,
        success=False,
        error=f"local-first: {problem}; cloud fallback cap reached",
    )


def _carry_frame_condition(local_result: Any, cloud_result: Any) -> None:
    """Keep the local low-light / IR reading on an escalated cloud answer so
    colour is still ignored for matching on that frame."""
    local_ident = getattr(local_result, "identification", None)
    cloud_ident = getattr(cloud_result, "identification", None)
    if not (isinstance(local_ident, dict) and isinstance(cloud_ident, dict)):
        return
    condition = local_ident.get("frame_condition")
    if condition and "frame_condition" not in cloud_ident and cloud_ident.get("object_type") != "none":
        cloud_ident["frame_condition"] = condition
