/**
 * TypeScript type definitions for Camera API
 * Mirrors backend Pydantic schemas from backend/app/schemas/camera.py
 */

import type { CameraStreamConfig } from './stream-config';

/**
 * Camera type literal (legacy field)
 */
export type CameraType = 'rtsp' | 'usb';

/**
 * Camera source type (Phase 2: includes protect)
 */
export type CameraSourceType = 'rtsp' | 'usb' | 'protect';

/**
 * Motion sensitivity levels
 */
export type MotionSensitivity = 'low' | 'medium' | 'high';

/**
 * Motion detection algorithm options
 */
export type MotionAlgorithm = 'mog2' | 'knn' | 'frame_diff';

/**
 * AI analysis mode options (Phase 3)
 * - single_frame: Uses event thumbnail only (fastest, lowest cost)
 * - multi_frame: Extracts 5 frames from video clip (balanced)
 * - video_native: Sends full video to AI (best quality, highest cost, Protect only)
 */
export type AnalysisMode = 'single_frame' | 'multi_frame' | 'video_native';

/**
 * HomeKit stream quality options (Phase 7 - Story P7-3.1)
 * Controls resolution, fps, and bitrate for HomeKit camera streaming
 * - low: 640x480, 15fps, 500kbps - Best for slow networks
 * - medium: 1280x720, 25fps, 1500kbps - Balanced quality/bandwidth
 * - high: 1920x1080, 30fps, 3000kbps - Best quality, high bandwidth
 */
export type HomeKitStreamQuality = 'low' | 'medium' | 'high';

/**
 * Detection zone vertex coordinate
 * Normalized to 0-1 scale relative to image dimensions
 */
export interface IZoneVertex {
  x: number; // 0-1 range
  y: number; // 0-1 range
}

/**
 * Detection zone polygon (matches backend DetectionZone schema)
 * Vertices normalized to 0-1 scale for responsive display
 */
export interface IDetectionZone {
  id: string;
  name: string;
  vertices: IZoneVertex[]; // Minimum 3 vertices for valid polygon
  enabled: boolean;
}

/**
 * Time range for detection schedule (Phase 5 - Story P5-5.4)
 * Represents a single active time window
 */
export interface ITimeRange {
  start_time: string; // Format: "HH:MM" (24-hour)
  end_time: string;   // Format: "HH:MM" (24-hour)
}

/**
 * Detection schedule configuration (matches backend DetectionSchedule schema)
 * Controls when motion detection is active based on time and day
 *
 * Supports multiple time ranges per day (Phase 5 - Story P5-5.4):
 * - time_ranges: Array of time windows (preferred, max 4 per day)
 * - start_time/end_time: Legacy single range format (backward compatibility)
 */
export interface IDetectionSchedule {
  enabled: boolean;
  time_ranges?: ITimeRange[];  // NEW: Array of time ranges (min 1, max 4)
  days: number[];              // 0-6 (Monday-Sunday per Python weekday())
  // Legacy fields for backward compatibility:
  start_time?: string;         // DEPRECATED: Use time_ranges instead
  end_time?: string;           // DEPRECATED: Use time_ranges instead
}

/**
 * Complete camera object (matches backend CameraResponse)
 */
export interface ICamera {
  id: string;
  name: string;
  type: CameraType;
  rtsp_url?: string;
  username?: string;
  device_index?: number;
  frame_rate: number;
  is_enabled: boolean;
  motion_enabled: boolean; // Whether motion detection is active
  motion_sensitivity: MotionSensitivity;
  motion_cooldown: number;
  motion_algorithm: MotionAlgorithm;
  detection_zones?: IDetectionZone[] | null; // Optional array of detection zones (max 10)
  detection_schedule?: IDetectionSchedule | null; // Optional detection schedule configuration
  // Phase 3: AI analysis mode
  analysis_mode: AnalysisMode; // AI analysis mode for event processing
  // Phase 7: HomeKit stream quality (Story P7-3.1)
  homekit_stream_quality: HomeKitStreamQuality; // HomeKit streaming quality level
  // Phase 6: Audio settings
  audio_enabled: boolean; // Whether audio capture is enabled
  audio_codec?: string | null; // Detected audio codec
  audio_event_types?: string[] | null; // Audio event types to detect: glass_break, gunshot, scream, doorbell
  audio_threshold?: number | null; // Per-camera confidence threshold override (0.0-1.0)
  // Phase 2: UniFi Protect integration fields
  source_type: CameraSourceType; // 'rtsp', 'usb', or 'protect'
  protect_controller_id?: string | null; // Foreign key to protect_controllers
  protect_camera_id?: string | null; // Native Protect camera ID
  protect_camera_type?: string | null; // Protect camera type/model (e.g., "G4 Doorbell Pro")
  smart_detection_types?: string[] | null; // JSON array: ["person", "vehicle", "package", "animal"]
  is_doorbell?: boolean; // Whether camera is a doorbell
  // #691 Phase 3: per-camera Protect stream override (null = inherit all defaults)
  stream_config?: CameraStreamConfig | null;
  created_at: string; // ISO 8601 datetime
  updated_at: string; // ISO 8601 datetime
}

/**
 * Camera creation payload (matches backend CameraCreate)
 */
export interface ICameraCreate {
  name: string;
  type: CameraType;
  rtsp_url?: string | null;
  username?: string | null;
  password?: string | null;
  device_index?: number | null;
  frame_rate?: number;
  is_enabled?: boolean;
  motion_enabled?: boolean;
  motion_sensitivity?: MotionSensitivity;
  motion_cooldown?: number;
  motion_algorithm?: MotionAlgorithm;
  detection_zones?: IDetectionZone[];
  detection_schedule?: IDetectionSchedule | null;
  analysis_mode?: AnalysisMode; // Phase 3: AI analysis mode
  homekit_stream_quality?: HomeKitStreamQuality; // Phase 7: HomeKit stream quality
  // Phase 6: Audio settings
  audio_enabled?: boolean;
  audio_event_types?: string[];
  audio_threshold?: number | null;
  // #691 Phase 3: per-camera Protect stream override (null/omitted = inherit)
  stream_config?: CameraStreamConfig | null;
}

/**
 * Camera update payload (matches backend CameraUpdate)
 * All fields optional for partial updates
 */
export interface ICameraUpdate {
  name?: string;
  rtsp_url?: string | null;
  username?: string | null;
  password?: string | null;
  frame_rate?: number;
  is_enabled?: boolean;
  motion_enabled?: boolean;
  motion_sensitivity?: MotionSensitivity;
  motion_cooldown?: number;
  motion_algorithm?: MotionAlgorithm;
  device_index?: number | null;
  detection_zones?: IDetectionZone[];
  detection_schedule?: IDetectionSchedule | null;
  analysis_mode?: AnalysisMode; // Phase 3: AI analysis mode
  homekit_stream_quality?: HomeKitStreamQuality; // Phase 7: HomeKit stream quality
  // Phase 6: Audio settings
  audio_enabled?: boolean;
  audio_event_types?: string[];
  audio_threshold?: number | null;
  // #691 Phase 3: replaces the stored override; null or {} inherits every default
  // without restarting capture. Omit to leave it unchanged.
  stream_config?: CameraStreamConfig | null;
}

/**
 * Camera connection test response (matches backend CameraTestResponse)
 */
export interface ICameraTestResponse {
  success: boolean;
  message: string;
  thumbnail?: string; // Base64-encoded JPEG with data URI prefix
}

/**
 * API error response structure
 */
export interface IApiError {
  detail: string;
  status_code?: number;
  errors?: Array<{
    field: string;
    message: string;
  }>;
}

// ============================================================================
// Live Streaming Types (Story P16-2.3)
// ============================================================================

/**
 * Stream quality levels for live viewing
 */
export type StreamQuality = 'low' | 'medium' | 'high';

/**
 * Stream quality option (matches backend StreamQualityOption)
 */
export interface IStreamQualityOption {
  id: StreamQuality;
  label: string;
  resolution: string;
  fps: number;
}

/**
 * Stream info response (matches backend StreamInfoResponse)
 */
export interface IStreamInfo {
  camera_id: string;
  type: string;
  websocket_path: string;
  snapshot_path: string;
  quality_options: IStreamQualityOption[];
  default_quality: StreamQuality;
  current_clients: number;
  max_clients_available: number;
  is_available: boolean;
}

/**
 * Stream snapshot response (matches backend StreamSnapshotResponse)
 */
export interface IStreamSnapshot {
  success: boolean;
  timestamp: string;
  quality: StreamQuality;
  image_base64?: string;
  error?: string;
}

/**
 * Stream metrics response (matches backend StreamMetricsResponse)
 */
export interface IStreamMetrics {
  active_streams: number;
  total_clients: number;
  max_concurrent: number;
  streams_started_total: number;
  streams_stopped_total: number;
  connection_errors_total: number;
}

/**
 * WebSocket control message from client
 */
export interface IStreamWebSocketMessage {
  type: 'quality_change' | 'ping';
  quality?: StreamQuality;
}

/**
 * WebSocket control response from server
 */
export interface IStreamWebSocketResponse {
  type: 'quality_changed' | 'pong' | 'error' | 'info';
  quality?: StreamQuality;
  message?: string;
  timestamp?: string;
}
