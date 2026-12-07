/**
 * Protect stream configuration types (#691 Phase 3 PR4).
 *
 * Mirrors backend/app/schemas/stream_config.py (CameraStreamConfig,
 * EffectiveStreamConfig, StreamStatusResponse) and the 8 runtime-overridable
 * Protect stream fields on SystemSettings / SystemSettingsUpdate.
 */

/** Protect RTSPS channel. */
export type StreamChannel = 'low' | 'medium' | 'high';

/**
 * Detector loop mode. `continuous` applies only to the Low motion/detector
 * loop; it never makes timer-driven VLM calls.
 */
export type StreamMode = 'motion_gated' | 'continuous';

/** What starts an analysis. Protect smart-detect is the only trigger today. */
export type StreamTriggerSource = 'protect_smart_detect';

/** Where a resolved value came from: camera override, system setting, or .env/default. */
export type StreamConfigSource = 'camera' | 'system' | 'env';

/**
 * Partial per-camera override stored in `cameras.stream_config`.
 * A missing or `null` field inherits the global default.
 */
export interface CameraStreamConfig {
  stream_channel?: StreamChannel | null;
  sample_fps?: number | null;
  mode?: StreamMode | null;
  ring_enabled?: boolean | null;
  ring_seconds?: number | null;
  vlm_frames?: number | null;
  vlm_window_seconds?: number | null;
  vlm_anchor_offset_seconds?: number | null;
  trigger_source?: StreamTriggerSource | null;
}

/** Keys of CameraStreamConfig that the UI lets admins edit. */
export type EditableStreamField = Exclude<keyof CameraStreamConfig, 'trigger_source'>;

/** Fully resolved stream configuration for one camera (EffectiveStreamConfig). */
export interface ResolvedStreamConfig {
  /** Global PROTECT_STREAM_ENABLED master switch. */
  enabled: boolean;
  stream_channel: StreamChannel;
  sample_fps: number;
  mode: StreamMode;
  ring_enabled: boolean;
  ring_seconds: number;
  /** Frames per VLM call, clamped to LOCAL_VLM_MAX_FRAMES. */
  vlm_frames: number;
  vlm_window_seconds: number;
  vlm_anchor_offset_seconds: number;
  trigger_source: StreamTriggerSource;
  /** Long side of the detection-time key frame (VLM_FRAME_MAX_SIDE). */
  frame_max_side: number;
  /** Where each field came from. */
  sources: Partial<Record<keyof CameraStreamConfig, StreamConfigSource>>;
  /** True when the camera has no override at all. */
  inherited: boolean;
}

/** Response of GET /api/v1/cameras/{camera_id}/stream-status. */
export interface CameraStreamStatus {
  camera_id: string;
  active: boolean;
  connected: boolean;
  channel: StreamChannel | null;
  measured_fps: number;
  ring_depth_seconds: number;
  reconnect_count: number;
  /** Short sanitized error code (e.g. `timeout`); never a URL or raw text. */
  last_error: string | null;
  ring_active: boolean;
  ring_channel: StreamChannel | null;
  ring_bytes: number;
  effective_config: ResolvedStreamConfig;
}

/** Data of GET/PUT /api/v1/protect/controllers/{id}/cameras/{protectCameraId}/stream-config. */
export interface ProtectCameraStreamConfigData {
  camera_id: string;
  protect_camera_id: string;
  name: string;
  stream_config: CameraStreamConfig | null;
  effective_stream_config: ResolvedStreamConfig;
}

/**
 * The 8 runtime-overridable global Protect stream defaults on
 * GET/PUT /api/v1/system/settings. `null` means "not overridden" (the .env
 * default applies). In PUT, an explicit `null` clears a stored override and an
 * omitted field is left unchanged.
 */
export interface SystemStreamSettings {
  protect_stream_channel: StreamChannel | null;
  protect_stream_sample_fps: number | null;
  protect_stream_mode: StreamMode | null;
  protect_ring_enabled: boolean | null;
  protect_ring_seconds: number | null;
  vlm_frames: number | null;
  vlm_window_seconds: number | null;
  vlm_anchor_offset_seconds: number | null;
}

export type SystemStreamSettingKey = keyof SystemStreamSettings;
