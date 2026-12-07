"""Per-camera Protect stream configuration (#691 Phase 3, PR1).

``CameraStreamConfig`` is the partial override stored as JSON text in
``cameras.stream_config``. Every field is optional: a missing or ``null`` field
inherits the global default, and a ``NULL`` column inherits everything.
``EffectiveStreamConfig`` is the fully resolved result of merging an override
over the global defaults (see ``app.services.stream_config``).

The Protect stream manager (PR2) reads the resolved values; live event/VLM
processing does not use them yet.
"""
from typing import Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

StreamChannel = Literal["low", "medium", "high"]
StreamMode = Literal["motion_gated", "continuous"]
# Protect smart-detect is the only trigger for now. An optional on-host
# detector (e.g. "yolox_tiny") would be added to this Literal later.
TriggerSource = Literal["protect_smart_detect"]
ConfigSource = Literal["camera", "system", "env"]

# Bounds shared by the global Settings, system-setting overrides, and the
# per-camera override so all three validate the same way.
SAMPLE_FPS_MIN, SAMPLE_FPS_MAX = 0.5, 2.0
RING_SECONDS_MIN, RING_SECONDS_MAX = 2, 30
VLM_FRAMES_MIN, VLM_FRAMES_MAX = 1, 8
VLM_WINDOW_MIN, VLM_WINDOW_MAX = 0.5, 10.0
VLM_ANCHOR_OFFSET_MIN, VLM_ANCHOR_OFFSET_MAX = 0.0, 5.0

STREAM_CONFIG_FIELDS = (
    "stream_channel",
    "sample_fps",
    "mode",
    "ring_enabled",
    "ring_seconds",
    "vlm_frames",
    "vlm_window_seconds",
    "vlm_anchor_offset_seconds",
    "trigger_source",
)


class CameraStreamConfig(BaseModel):
    """Partial per-camera override. Unknown keys are rejected (422)."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {"vlm_frames": 4},
                {"ring_enabled": True, "ring_seconds": 10},
                {"stream_channel": "medium", "sample_fps": 2.0, "mode": "continuous"},
            ]
        },
    )

    stream_channel: Optional[StreamChannel] = Field(
        None, description="Protect RTSPS channel for the motion/detector loop: low, medium, or high"
    )
    sample_fps: Optional[float] = Field(
        None, ge=SAMPLE_FPS_MIN, le=SAMPLE_FPS_MAX, description="Decoded frames per second (0.5-2.0)"
    )
    mode: Optional[StreamMode] = Field(
        None,
        description="motion_gated, or continuous (Low motion/detector loop only; never timer-driven VLM calls)",
    )
    ring_enabled: Optional[bool] = Field(
        None, description="Keep a High-channel compressed packet ring for detection-time key frames"
    )
    ring_seconds: Optional[int] = Field(
        None, ge=RING_SECONDS_MIN, le=RING_SECONDS_MAX, description="Ring depth in seconds (2-30)"
    )
    vlm_frames: Optional[int] = Field(
        None, ge=VLM_FRAMES_MIN, le=VLM_FRAMES_MAX, description="Frames per VLM call (1-8)"
    )
    vlm_window_seconds: Optional[float] = Field(
        None,
        ge=VLM_WINDOW_MIN,
        le=VLM_WINDOW_MAX,
        description="Window around the detection time the VLM frames are taken from (0.5-10 s)",
    )
    vlm_anchor_offset_seconds: Optional[float] = Field(
        None,
        ge=VLM_ANCHOR_OFFSET_MIN,
        le=VLM_ANCHOR_OFFSET_MAX,
        description=(
            "Seconds after the event start the VLM window is centred when Protect gives no "
            "detection peak (0-5 s; 0 = centre on the start)"
        ),
    )
    trigger_source: Optional[TriggerSource] = Field(
        None, description="What starts an analysis: protect_smart_detect"
    )

    def overrides(self) -> Dict[str, object]:
        """Only the fields this camera actually overrides."""
        return self.model_dump(exclude_none=True)


class EffectiveStreamConfig(BaseModel):
    """Resolved stream configuration for one camera."""

    enabled: bool = Field(..., description="Global PROTECT_STREAM_ENABLED master switch")
    stream_channel: StreamChannel
    sample_fps: float
    mode: StreamMode
    ring_enabled: bool
    ring_seconds: int
    vlm_frames: int = Field(..., description="Frames per VLM call, clamped to LOCAL_VLM_MAX_FRAMES")
    vlm_window_seconds: float
    vlm_anchor_offset_seconds: float
    trigger_source: TriggerSource
    frame_max_side: int = Field(..., description="Long side of the detection-time key frame (VLM_FRAME_MAX_SIDE)")
    sources: Dict[str, ConfigSource] = Field(
        default_factory=dict,
        description="Where each field came from: camera override, system setting, or env/default",
    )
    inherited: bool = Field(..., description="True when the camera has no override at all")


class StreamStatusResponse(BaseModel):
    """Live Protect stream status for one camera (PR2).

    All live fields keep their inactive defaults when PROTECT_STREAM_ENABLED is
    false or no reader runs for the camera. ``last_error`` is a short fixed code
    (e.g. ``timeout``, ``stream_url_unavailable``); stream URLs and raw error
    text are never returned.
    """

    camera_id: str
    active: bool = Field(False, description="Whether a stream reader is running for this camera")
    connected: bool = Field(False, description="Whether the detector-channel reader is connected")
    channel: Optional[StreamChannel] = Field(None, description="Channel the detector reader is reading")
    measured_fps: float = Field(0.0, description="Video packets per second received on the detector channel")
    ring_depth_seconds: float = Field(0.0, description="Seconds of compressed video held in the ring")
    reconnect_count: int = Field(0, description="Reconnect attempts across this camera's readers")
    last_error: Optional[str] = Field(None, description="Most recent sanitized error code, if any")
    ring_active: bool = Field(False, description="Whether a High-channel packet ring is being filled")
    ring_channel: Optional[StreamChannel] = Field(None, description="Channel feeding the ring (high)")
    ring_bytes: int = Field(0, description="Compressed bytes held in the ring (capped by PROTECT_RING_MAX_MB)")
    effective_config: EffectiveStreamConfig
