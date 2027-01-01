/**
 * API Client for ArgusAI Backend
 * Base URL configured via NEXT_PUBLIC_API_URL environment variable
 */

import type {
  ICamera,
  ICameraCreate,
  ICameraUpdate,
  ICameraTestResponse,
  IStreamInfo,
  IStreamSnapshot,
  IStreamMetrics,
  StreamQuality,
} from '@/types/camera';
import type {
  IEvent,
  IEventFilters,
  IEventsResponse,
  IEventFeedback,  // Story P4-5.1
  IFeedbackStats,  // Story P4-5.2
  IPromptInsightsResponse,  // Story P4-5.4
  IApplySuggestionRequest,  // Story P4-5.4
  IApplySuggestionResponse,  // Story P4-5.4
  IABTestResultsResponse,  // Story P4-5.4
  IPromptHistoryResponse,  // Story P4-5.4
} from '@/types/event';
import type {
  SystemSettings,
  StorageStats,
  AIKeyTestRequest,
  AIKeyTestResponse,
  DeleteDataResponse,
  IAIUsageResponse,
  IAIUsageQueryParams,
  ICostCapStatus,
  MQTTConfigResponse,
  MQTTConfigUpdate,
  MQTTStatusResponse,
  MQTTTestRequest,
  MQTTTestResponse,
  MQTTPublishDiscoveryResponse,
  MQTTTestMessageResponse,
  SMTPSettingsResponse,
  SMTPSettingsUpdate,
  SMTPTestResponse,
} from '@/types/settings';
import type {
  IAlertRule,
  IAlertRuleCreate,
  IAlertRuleUpdate,
  IAlertRuleListResponse,
  IAlertRuleTestRequest,
  IAlertRuleTestResponse,
  IWebhookTestRequest,
  IWebhookTestResponse,
  IWebhookLogsFilter,
  IWebhookLogsResponse,
} from '@/types/alert-rule';
import type {
  INotification,
  INotificationListResponse,
  IMarkReadResponse,
  IDeleteNotificationResponse,
  IBulkDeleteResponse,
} from '@/types/notification';
import type {
  SystemHealth,
  LogsResponse,
  LogsQueryParams,
  LogFilesResponse,
  AIResilienceData,
  AIProcessingRecord,
  HotCamera,
  HotEntity,
  CircuitBreakerConfig,
  CircuitBreakerStatus,
} from '@/types/monitoring';
import type {
  IUser,
  ILoginRequest,
  ILoginResponse,
  IChangePasswordRequest,
  IMessageResponse,
  ISetupStatusResponse,
  IUserCreate,
  IUserCreateResponse,
  IUserUpdate,
  IPasswordResetResponse,
  ISession,
  ISessionRevokeResponse,
} from '@/types/auth';
import type {
  IBackupResponse,
  IRestoreResponse,
  IBackupListResponse,
  IValidationResponse,
  IBackupOptions,
  IRestoreOptions,
} from '@/types/backup';
import type {
  IDiscoveryResponse,
  IDiscoveryStatusResponse,
  IDeviceDetailsResponse,
  ITestConnectionResponse,
} from '@/types/discovery';
import type {
  IAPIKeyCreateRequest,
  IAPIKeyCreateResponse,
  IAPIKeyListItem,
  IAPIKeyUsage,
} from '@/types/api-key';
import type {
  CameraStreamConfig,
  CameraStreamStatus,
  ProtectCameraStreamConfigData,
} from '@/types/stream-config';
import { describeHttpError } from '@/lib/csrf-error';

// Use empty string for relative URLs when proxying through Next.js rewrites
// Set NEXT_PUBLIC_API_URL='' to use relative URLs (recommended for SSL frontend + non-SSL backend)
const API_BASE_URL = process.env.NEXT_PUBLIC_API_URL ?? '';
const API_V1_PREFIX = '/api/v1';

// Exported types for Protect cameras
export interface ProtectDiscoveredCamera {
  protect_id: string;
  protect_camera_id: string;
  name: string;
  type: string;
  model: string;
  mac: string;
  host: string | null;
  is_connected: boolean;
  is_online?: boolean;
  is_doorbell: boolean;
  has_package_camera: boolean;
  smart_detection_capabilities: string[];
  is_enabled_for_ai: boolean;
  smart_detection_types?: string[]; // Configured filter types for enabled cameras (matches backend schema)
  camera_id?: string; // Database camera UUID if enabled
  analysis_mode?: string;
  is_new?: boolean;
  stream_config?: CameraStreamConfig | null; // #691 Phase 3: stored per-camera override
}

// Legacy keys cleared on load (CR-011 / #601). Web auth is cookie-only.
const AUTH_TOKEN_KEY = 'auth_token';
const LEGACY_AUTH_KEYS = [AUTH_TOKEN_KEY, 'refresh_token', 'access_token'] as const;

/**
 * Remove any browser-readable auth tokens left from older builds.
 * Safe to call repeatedly; no-ops on the server.
 */
export function clearLegacyBrowserTokens(): void {
  if (typeof window === 'undefined') return;
  for (const key of LEGACY_AUTH_KEYS) {
    try {
      localStorage.removeItem(key);
      sessionStorage.removeItem(key);
    } catch {
      // ignore quota / private-mode failures
    }
  }
}

/** @deprecated Web sessions use HttpOnly cookies only (CR-011). No-op. */
export function setAuthToken(_token: string): void {
  clearLegacyBrowserTokens();
}

/** Clear legacy browser token storage (cookies are cleared by /auth/logout). */
export function clearAuthToken(): void {
  clearLegacyBrowserTokens();
}

/**
 * @deprecated Always false for cookie-only web auth. Prefer AuthContext.isAuthenticated.
 */
export function hasAuthToken(): boolean {
  return false;
}

// Clear leftovers as soon as this module evaluates in the browser.
clearLegacyBrowserTokens();

/**
 * Headers for direct fetch calls. Web auth relies on credentials: 'include'
 * (HttpOnly cookies); do not attach a Bearer token from browser storage.
 */
function getAuthHeaders(): HeadersInit {
  return {};
}

/**
 * Custom API error class
 */
export class ApiError extends Error {
  statusCode: number;
  details?: unknown;
  errorCode?: string;

  constructor(message: string, statusCode: number, details?: unknown, errorCode?: string) {
    super(message);
    this.name = 'ApiError';
    this.statusCode = statusCode;
    this.details = details;
    const fromDetails =
      details && typeof details === 'object' && 'error_code' in details
        ? (details as { error_code?: unknown }).error_code
        : undefined;
    this.errorCode = errorCode ?? (typeof fromDetails === 'string' ? fromDetails : undefined);
  }
}

/**
 * Base fetch wrapper with error handling
 */
// Flag + promise to prevent multiple simultaneous refresh calls
let isRefreshing = false;
let refreshPromise: Promise<boolean> | null = null;

type FetchPriority = 'high' | 'low' | 'auto';
type ApiRequestInit = RequestInit & { priority?: FetchPriority };

async function apiFetch<T>(
  endpoint: string,
  options?: ApiRequestInit,
  _retryAttempt = 0
): Promise<T> {
  const url = `${API_BASE_URL}${API_V1_PREFIX}${endpoint}`;

  try {
    // Cookie session only (CR-011): credentials include HttpOnly access_token.
    const headers: HeadersInit = {
      'Content-Type': 'application/json',
      ...options?.headers,
    };

    const response = await fetch(url, {
      ...options,
      credentials: 'include',
      headers,
    } as RequestInit);

    // Parse response body
    const data = await response.json().catch(() => null);

    // Automatic cookie refresh on 401 (refresh_token HttpOnly cookie).
    if (response.status === 401 && _retryAttempt === 0) {
      if (!isRefreshing) {
        isRefreshing = true;
        refreshPromise = (async () => {
          try {
            const refreshResponse = await fetch(`${API_BASE_URL}${API_V1_PREFIX}/auth/refresh`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              credentials: 'include',
            });

            if (refreshResponse.ok) {
              clearLegacyBrowserTokens();
              return true;
            }

            clearAuthToken();
            let eventType = 'session-expired';
            try {
              const errorData = await refreshResponse.clone().json();
              const detail = errorData?.detail || '';
              if (detail.includes('suspicious activity') || detail.includes('reuse')) {
                eventType = 'session-revoked-security';
              }
            } catch (_) {
              // ignore JSON parse errors
            }
            if (typeof window !== 'undefined') {
              window.dispatchEvent(new CustomEvent(eventType));
            }
            return false;
          } catch (_err) {
            clearAuthToken();
            return false;
          } finally {
            isRefreshing = false;
            refreshPromise = null;
          }
        })();
      }

      const refreshSuccess = await (refreshPromise ?? Promise.resolve(false));
      if (refreshSuccess) {
        return apiFetch<T>(endpoint, options, 1);
      }
      throw new ApiError('Session expired. Please log in again.', 401, data);
    }

    if (!response.ok) {
      const described = describeHttpError(response.status, response.statusText, data);
      throw new ApiError(described.message, response.status, data, described.errorCode);
    }

    return data as T;
  } catch (error) {
    // Re-throw ApiError as-is
    if (error instanceof ApiError) {
      throw error;
    }

    // Network or parsing errors
    if (error instanceof Error) {
      throw new ApiError(
        error.message || 'Network error occurred',
        0,
        error
      );
    }

    // Unknown errors
    throw new ApiError('An unexpected error occurred', 0, error);
  }
}

/**
 * Camera API client
 */
/** One reference crop in an entity's gallery. */
export interface IEntityGalleryItem {
  id: string;
  entity_id: string;
  kind: string;
  model_version: string;
  dominant_color?: string | null;
  source_event_id?: string | null;
  source_observation_id?: string | null;
  has_crop: boolean;
  created_at?: string | null;
}

export interface IEntityGalleryResponse {
  entity_id: string;
  items: IEntityGalleryItem[];
}

export interface IEntityGalleryEnrollResponse {
  status: string;
  message?: string | null;
  items: IEntityGalleryItem[];
}

export const apiClient = {
  /**
   * #691 S5: AI audit (local vs cloud) endpoints from S4b (#734).
   * Raw transport only; every backend field name lives in lib/ai-audit.ts.
   */
  aiAudit: {
    get: async (path: string): Promise<unknown> => apiFetch<unknown>(`/ai-audit${path}`),
    put: async (path: string, body: unknown): Promise<unknown> =>
      apiFetch<unknown>(`/ai-audit${path}`, { method: 'PUT', body: JSON.stringify(body) }),
  },
  cameras: {
    /**
     * Get all cameras
     */
    list: async (): Promise<ICamera[]> => {
      return apiFetch('/cameras');
    },

    /**
     * Get single camera by ID
     */
    get: async (id: string): Promise<ICamera> => {
      return apiFetch(`/cameras/${id}`);
    },

    /**
     * Create new camera
     */
    create: async (camera: ICameraCreate): Promise<ICamera> => {
      return apiFetch('/cameras', {
        method: 'POST',
        body: JSON.stringify(camera),
      });
    },

    /**
     * Update camera
     */
    update: async (id: string, camera: ICameraUpdate): Promise<ICamera> => {
      return apiFetch(`/cameras/${id}`, {
        method: 'PUT',
        body: JSON.stringify(camera),
      });
    },

    /**
     * Delete camera
     */
    delete: async (id: string): Promise<void> => {
      return apiFetch(`/cameras/${id}`, {
        method: 'DELETE',
      });
    },

    /**
     * Test camera connection
     */
    test: async (id: string): Promise<ICameraTestResponse> => {
      return apiFetch(`/cameras/${id}/test`, {
        method: 'POST',
      });
    },

    /**
     * Test camera connection with provided credentials (before creating)
     */
    testConnection: async (data: {
      rtsp_url?: string;
      usb_device_index?: number;
      username?: string;
      password?: string;
    }): Promise<ICameraTestResponse> => {
      return apiFetch('/cameras/test', {
        method: 'POST',
        body: JSON.stringify(data),
      });
    },

    /**
     * Start camera streaming
     */
    start: async (id: number): Promise<{ status: string; camera_id: number }> => {
      return apiFetch(`/cameras/${id}/start`, {
        method: 'POST',
      });
    },

    /**
     * Stop camera streaming
     */
    stop: async (id: number): Promise<{ status: string; camera_id: number }> => {
      return apiFetch(`/cameras/${id}/stop`, {
        method: 'POST',
      });
    },

    /**
     * Get live preview frame for camera
     */
    getPreviewUrl: (id: number): string => {
      return `${API_BASE_URL}${API_V1_PREFIX}/cameras/${id}/preview`;
    },

    /**
     * Get camera preview with base64 thumbnail
     */
    preview: async (id: number | string): Promise<{ thumbnail_base64?: string; thumbnail_path?: string }> => {
      return apiFetch(`/cameras/${id}/preview`, { priority: 'low' });
    },

    /**
     * Trigger manual analysis of camera frame
     */
    analyze: async (id: number | string): Promise<{ event_id?: number; message: string }> => {
      return apiFetch(`/cameras/${id}/analyze`, {
        method: 'POST',
      });
    },

    // ============================================================================
    // Live Streaming (Story P16-2.3)
    // ============================================================================

    /**
     * Get stream info for a camera
     * Returns stream URL, quality options, and client count
     * @param cameraId Camera ID
     */
    getStreamInfo: async (cameraId: string): Promise<IStreamInfo> => {
      return apiFetch(`/cameras/${encodeURIComponent(cameraId)}/stream/info`);
    },

    /**
     * Get current snapshot from camera stream
     * @param cameraId Camera ID
     * @param quality Optional quality level (low, medium, high)
     */
    getStreamSnapshot: async (cameraId: string, quality?: StreamQuality): Promise<IStreamSnapshot> => {
      const params = new URLSearchParams();
      if (quality) params.set('quality', quality);
      const queryString = params.toString();
      return apiFetch(`/cameras/${encodeURIComponent(cameraId)}/stream/snapshot${queryString ? `?${queryString}` : ''}`, { priority: 'low' });
    },

    /**
     * Get WebSocket URL for live stream
     * @param cameraId Camera ID
     * @param quality Optional quality level
     */
    getStreamWebSocketUrl: (cameraId: string, quality?: StreamQuality): string => {
      const wsProtocol = typeof window !== 'undefined' && window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const host = typeof window !== 'undefined' ? window.location.host : 'localhost:3000';
      const params = quality ? `?quality=${quality}` : '';
      // Use /ws/stream path for better Cloudflare Tunnel compatibility
      // The /ws path prefix works reliably through Cloudflare Tunnel
      return `${wsProtocol}//${host}/ws/stream/${encodeURIComponent(cameraId)}${params}`;
    },

    /**
     * Get server-wide streaming metrics
     */
    getStreamMetrics: async (): Promise<IStreamMetrics> => {
      return apiFetch('/cameras/stream/metrics');
    },

    /**
     * Get live Protect stream status and resolved stream config (#691 Phase 3).
     * Live fields stay at their inactive defaults when PROTECT_STREAM_ENABLED
     * is false; effective_config.sources says where each value came from.
     */
    getStreamStatus: async (cameraId: string): Promise<CameraStreamStatus> => {
      return apiFetch(`/cameras/${encodeURIComponent(cameraId)}/stream-status`);
    },
  },

  events: {
    /**
     * Get events with filtering and pagination
     */
    list: async (filters?: IEventFilters): Promise<IEventsResponse> => {
      const params = new URLSearchParams();
      if (filters) {
        if (filters.skip !== undefined) params.set('offset', String(filters.skip));
        if (filters.limit !== undefined) params.set('limit', String(filters.limit));
        if (filters.camera_id !== undefined) params.set('camera_id', String(filters.camera_id));
        if (filters.start_time) params.set('start_time', filters.start_time);
        if (filters.end_time) params.set('end_time', filters.end_time);
        if (filters.source_type) params.set('source_type', filters.source_type);
        if (filters.smart_detection_type) params.set('smart_detection_type', filters.smart_detection_type);
        if (filters.search) params.set('search', filters.search);
        if (filters.time_range) params.set('time_range', filters.time_range);
        if (filters.has_thumbnail !== undefined) params.set('has_thumbnail', String(filters.has_thumbnail));
      }
      const queryString = params.toString();
      return apiFetch(`/events${queryString ? `?${queryString}` : ''}`);
    },

    /**
     * Get single event by ID
     */
    get: async (id: string): Promise<IEvent> => {
      return apiFetch(`/events/${id}`);
    },

    /**
     * Delete single event
     */
    delete: async (id: string): Promise<void> => {
      return apiFetch(`/events/${id}`, {
        method: 'DELETE',
      });
    },

    /**
     * Delete multiple events
     */
    deleteMany: async (ids: string[]): Promise<{
      deleted_count: number;
      thumbnails_deleted?: number;
      frames_deleted?: number;
      videos_deleted?: number;
      clips_deleted?: number;
      space_freed_mb?: number;
      not_found_count?: number;
      success?: boolean;
      partial?: boolean;
      failed_count?: number;
      failed_items?: Array<{
        event_id: string;
        kind: string;
        reason: string;
        stored_path?: string;
      }>;
    }> => {
      const queryParams = ids.map(id => `event_ids=${encodeURIComponent(id)}`).join('&');
      return apiFetch(`/events/bulk?${queryParams}`, {
        method: 'DELETE',
      });
    },

    /**
     * Delete all events
     */
    deleteAll: async (): Promise<{ deleted_count: number }> => {
      return apiFetch('/events/all', {
        method: 'DELETE',
      });
    },

    /**
     * Get event thumbnail URL
     */
    getThumbnailUrl: (id: number): string => {
      return `${API_BASE_URL}${API_V1_PREFIX}/events/${id}/thumbnail`;
    },

    /**
     * Get event statistics
     */
    stats: async (params?: {
      days?: number;
      camera_id?: number;
    }): Promise<{
      total_events: number;
      events_by_day: Array<{ date: string; count: number }>;
      events_by_camera: Array<{ camera_id: number; camera_name: string; count: number }>;
      events_by_hour: Array<{ hour: number; count: number }>;
    }> => {
      const searchParams = new URLSearchParams();
      if (params?.days) searchParams.set('days', String(params.days));
      if (params?.camera_id) searchParams.set('camera_id', String(params.camera_id));
      const queryString = searchParams.toString();
      return apiFetch(`/events/stats${queryString ? `?${queryString}` : ''}`);
    },

    /**
     * Get correlated events for a specific event (Story P3-2.5)
     * @param id Event ID
     * @param params Optional parameters
     * @returns List of correlated events sharing the same correlation_group_id
     */
    getCorrelated: async (id: number, params?: {
      limit?: number;
    }): Promise<{
      event_id: number;
      correlation_group_id: string | null;
      correlated_events: Array<{
        id: number;
        camera_id: number;
        camera_name: string;
        timestamp: string;
        smart_detection_type: string | null;
        description: string;
        thumbnail_path: string | null;
      }>;
      total_correlated: number;
    }> => {
      const searchParams = new URLSearchParams();
      if (params?.limit) searchParams.set('limit', String(params.limit));
      const queryString = searchParams.toString();
      return apiFetch(`/events/${id}/correlated${queryString ? `?${queryString}` : ''}`);
    },

    // ========================================================================
    // Feedback endpoints (Story P4-5.1, P4-5.2)
    // ========================================================================

    /**
     * Submit feedback for an event's AI description (Story P4-5.1)
     * @param eventId Event ID
     * @param feedback Feedback data (rating, optional correction, optional correction_type)
     * @returns Updated event with feedback
     */
    submitFeedback: async (eventId: string, feedback: {
      rating: 'helpful' | 'not_helpful';
      correction?: string | null;
      correction_type?: 'not_package' | null;  // Story P9-3.3
    }): Promise<IEvent> => {
      return apiFetch(`/events/${eventId}/feedback`, {
        method: 'POST',
        body: JSON.stringify(feedback),
      });
    },

    /**
     * Update existing feedback on an event (Story P10-4.3)
     * @param eventId Event ID
     * @param feedback Updated feedback data
     * @returns Updated feedback response
     */
    updateFeedback: async (eventId: string, feedback: {
      rating?: 'helpful' | 'not_helpful';
      correction?: string | null;
      correction_type?: 'not_package' | null;
    }): Promise<IEventFeedback> => {
      return apiFetch(`/events/${eventId}/feedback`, {
        method: 'PUT',
        body: JSON.stringify(feedback),
      });
    },

    /**
     * Delete feedback from an event (Story P10-4.3)
     * @param eventId Event ID
     */
    deleteFeedback: async (eventId: string): Promise<void> => {
      await apiFetch(`/events/${eventId}/feedback`, {
        method: 'DELETE',
      });
    },

    /**
     * Get feedback statistics for analytics (Story P4-5.2)
     * @param params Optional filter parameters
     * @returns Aggregated feedback statistics
     */
    getFeedbackStats: async (params?: {
      camera_id?: number;
      days?: number;
    }): Promise<IFeedbackStats> => {
      const searchParams = new URLSearchParams();
      if (params?.camera_id) searchParams.set('camera_id', String(params.camera_id));
      if (params?.days) searchParams.set('days', String(params.days));
      const queryString = searchParams.toString();
      return apiFetch(`/feedback/stats${queryString ? `?${queryString}` : ''}`);
    },

    /**
     * Get prompt insights (Story P4-5.4)
     * @returns Prompt improvement suggestions
     */
    getPromptInsights: async (): Promise<IPromptInsightsResponse> => {
      return apiFetch('/feedback/prompt-insights');
    },

    /**
     * Apply a prompt suggestion (Story P4-5.4)
     * @param request The suggestion to apply
     * @returns Result of applying the suggestion
     */
    applyPromptSuggestion: async (request: IApplySuggestionRequest): Promise<IApplySuggestionResponse> => {
      return apiFetch('/feedback/apply-suggestion', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },

    /**
     * Get A/B test results (Story P4-5.4)
     * @returns A/B test comparison data
     */
    getABTestResults: async (): Promise<IABTestResultsResponse> => {
      return apiFetch('/feedback/ab-test-results');
    },

    /**
     * Get prompt history (Story P4-5.4)
     * @param params Optional pagination parameters
     * @returns List of prompt versions and their performance
     */
    getPromptHistory: async (params?: {
      limit?: number;
      offset?: number;
    }): Promise<IPromptHistoryResponse> => {
      const searchParams = new URLSearchParams();
      if (params?.limit) searchParams.set('limit', String(params.limit));
      if (params?.offset) searchParams.set('offset', String(params.offset));
      const queryString = searchParams.toString();
      return apiFetch(`/feedback/prompt-history${queryString ? `?${queryString}` : ''}`);
    },

    /**
     * Re-analyze an event with a different analysis mode (Story P3-6.4)
     * @param eventId Event ID (UUID string) to re-analyze
     * @param analysisMode New analysis mode to use
     * @returns Updated event with new analysis
     */
    reanalyze: async (eventId: string, analysisMode: string): Promise<IEvent> => {
      return apiFetch(`/events/${eventId}/reanalyze`, {
        method: 'POST',
        body: JSON.stringify({ analysis_mode: analysisMode }),
      });
    },

    /**
     * Smart re-analyze with query-adaptive frame selection (Story P12-4.5)
     * @param eventId Event ID (UUID string) to re-analyze
     * @param query Natural language query to focus the analysis
     * @param options Additional options like top_k and use_cache
     * @returns Smart re-analysis response with frame scores
     */
    smartReanalyze: async (
      eventId: string,
      query: string,
      options?: {
        top_k?: number;
        min_similarity?: number;
        use_cache?: boolean;
        analysis_mode?: string;
      }
    ): Promise<{
      event_id: string;
      description: string;
      query: string;
      frames_selected: number;
      frames_available: number;
      top_frame_score: number;
      query_time_ms: number;
      scoring_time_ms: number;
    }> => {
      return apiFetch(`/events/${eventId}/smart-reanalyze`, {
        method: 'POST',
        body: JSON.stringify({
          query,
          top_k: options?.top_k ?? 5,
          min_similarity: options?.min_similarity ?? 0.2,
          use_cache: options?.use_cache ?? true,
          analysis_mode: options?.analysis_mode ?? 'multi_frame',
        }),
      });
    },

    /**
     * Get query suggestions for an event (Story P12-4.4)
     * @param eventId Event ID (UUID string)
     * @returns Query suggestions based on event type and detected objects
     */
    getQuerySuggestions: async (eventId: string): Promise<{
      event_id: string;
      suggestions: string[];
      smart_detection_type: string | null;
      objects_detected: string[];
    }> => {
      return apiFetch(`/events/${eventId}/query-suggestions`);
    },

    /**
     * Get today's package deliveries summary (Story P7-2.4)
     * Returns total count, breakdown by carrier, and recent 5 events
     * @returns Package delivery summary for dashboard widget
     */
    getPackageDeliveriesToday: async (): Promise<{
      total_count: number;
      by_carrier: Record<string, number>;
      recent_events: Array<{
        id: string;
        timestamp: string;
        delivery_carrier: string | null;
        delivery_carrier_display: string;
        camera_name: string;
        thumbnail_path: string | null;
      }>;
    }> => {
      return apiFetch('/events/packages/today');
    },

    /**
     * Get frames for an event (Story P8-2.2)
     * Returns list of frames used for AI analysis with URLs
     * @param eventId Event ID (UUID string)
     * @returns Event frames response with frame metadata and URLs
     */
    getFrames: async (eventId: string): Promise<{
      event_id: string;
      frames: Array<{
        id: string;
        event_id: string;
        frame_number: number;
        timestamp_offset_ms: number;
        width: number | null;
        height: number | null;
        file_size_bytes: number | null;
        created_at: string;
        url: string;
      }>;
      total_count: number;
      total_size_bytes: number;
    }> => {
      return apiFetch(`/events/${eventId}/frames`);
    },

    /**
     * Get URL for an event frame image (Story P8-2.2)
     * Returns relative URL to go through Next.js proxy and avoid CORS issues
     * @param eventId Event ID (UUID string)
     * @param frameNumber 1-indexed frame number
     * @returns Relative URL to the frame image
     */
    getFrameUrl: (eventId: string, frameNumber: number): string => {
      return `${API_V1_PREFIX}/events/${eventId}/frames/${frameNumber}`;
    },

    /**
     * Export events to JSON (NDJSON) or CSV (CR-012 / #602).
     * Partial export of event records only — not a restorable system backup.
     */
    exportEvents: async (
      format: 'json' | 'csv',
      filters?: {
        start_date?: string;
        end_date?: string;
        camera_id?: string;
        min_confidence?: number;
      }
    ): Promise<{ blob: Blob; filename: string }> => {
      const params = new URLSearchParams();
      params.set('format', format);
      if (filters?.start_date) params.set('start_date', filters.start_date);
      if (filters?.end_date) params.set('end_date', filters.end_date);
      if (filters?.camera_id) params.set('camera_id', filters.camera_id);
      if (filters?.min_confidence != null) {
        params.set('min_confidence', String(filters.min_confidence));
      }
      const response = await fetch(
        `${API_BASE_URL}${API_V1_PREFIX}/events/export?${params.toString()}`,
        {
          method: 'GET',
          credentials: 'include',
          headers: getAuthHeaders(),
        }
      );
      if (!response.ok) {
        throw new ApiError('Failed to export events', response.status);
      }
      const disposition = response.headers.get('Content-Disposition') || '';
      const match = disposition.match(/filename=([^;]+)/i);
      const fallback = `events_export.${format === 'csv' ? 'csv' : 'json'}`;
      const filename = match ? match[1].trim().replace(/"/g, '') : fallback;
      return { blob: await response.blob(), filename };
    },

    /**
     * Export events to CSV format (Story P11-5.4)
     * @param filters Optional filters (date range, camera)
     * @returns Blob containing CSV file
     */
    exportCsv: async (filters?: {
      start_date?: string;
      end_date?: string;
      camera_id?: string;
    }): Promise<Blob> => {
      const { blob } = await apiClient.events.exportEvents('csv', filters);
      return blob;
    },
  },

  settings: {
    /**
     * Get system settings
     */
    get: async (): Promise<SystemSettings> => {
      return apiFetch('/system/settings');
    },

    /**
     * Update system settings
     */
    update: async (settings: Partial<SystemSettings>): Promise<SystemSettings> => {
      return apiFetch('/system/settings', {
        method: 'PUT',
        body: JSON.stringify(settings),
      });
    },

    /**
     * Get storage statistics
     */
    storage: async (): Promise<StorageStats> => {
      return apiFetch('/system/storage');
    },

    /**
     * Test AI API key
     */
    testAIKey: async (request: AIKeyTestRequest): Promise<AIKeyTestResponse> => {
      return apiFetch('/system/test-key', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },

    /**
     * Delete all event data
     */
    deleteAllData: async (): Promise<DeleteDataResponse> => {
      return apiFetch('/system/data', {
        method: 'DELETE',
      });
    },

    /**
     * Get AI usage statistics (Story P3-3.2)
     */
    getAIUsage: async (params?: IAIUsageQueryParams): Promise<IAIUsageResponse> => {
      const searchParams = new URLSearchParams();
      if (params?.days) searchParams.set('days', String(params.days));
      if (params?.provider) searchParams.set('provider', params.provider);
      if (params?.camera_id) searchParams.set('camera_id', String(params.camera_id));
      const queryString = searchParams.toString();
      return apiFetch(`/system/ai-usage${queryString ? `?${queryString}` : ''}`);
    },

    /**
     * Get cost cap status (Story P3-7.3)
     */
    getCostCapStatus: async (): Promise<ICostCapStatus> => {
      return apiFetch('/system/ai-cost-status');
    },

    /**
     * Get AI providers configuration status (Story P2-5.2)
     */
    getAIProvidersStatus: async (): Promise<{
      providers: Array<{ provider: string; configured: boolean }>;
      order: string[];
    }> => {
      return apiFetch('/system/ai-providers');
    },

    /**
     * List per-provider AI model info: configured?, active model, override, and
     * the models the provider currently offers (for the model picker UI).
     */
    getAIModels: async (): Promise<{
      providers: Array<{
        provider: string;
        configured: boolean;
        active_model: string | null;
        override: string | null;
        available_models: string[];
      }>;
    }> => {
      return apiFetch('/system/ai-models');
    },

    /**
     * Pin a provider's model (model = id) or clear the pin (model = null) to
     * revert to dynamic resolution.
     */
    setAIModel: async (provider: string, model: string | null): Promise<{
      provider: string; model: string | null; status: string;
    }> => {
      return apiFetch(`/system/ai-models/${provider}`, {
        method: 'PUT',
        body: JSON.stringify({ model }),
      });
    },
  },

  alertRules: {
    /**
     * List all alert rules
     */
    list: async (): Promise<IAlertRuleListResponse> => {
      return apiFetch('/alert-rules');
    },

    /**
     * Get single alert rule
     */
    get: async (id: string): Promise<IAlertRule> => {
      return apiFetch(`/alert-rules/${id}`);
    },

    /**
     * Create alert rule
     */
    create: async (rule: IAlertRuleCreate): Promise<IAlertRule> => {
      return apiFetch('/alert-rules', {
        method: 'POST',
        body: JSON.stringify(rule),
      });
    },

    /**
     * Update alert rule
     */
    update: async (id: string, rule: IAlertRuleUpdate): Promise<IAlertRule> => {
      return apiFetch(`/alert-rules/${id}`, {
        method: 'PUT',
        body: JSON.stringify(rule),
      });
    },

    /**
     * Delete alert rule
     */
    delete: async (id: string): Promise<void> => {
      return apiFetch(`/alert-rules/${id}`, {
        method: 'DELETE',
      });
    },

    /**
     * Toggle alert rule enabled status
     */
    toggle: async (id: string, enabled: boolean): Promise<IAlertRule> => {
      return apiFetch(`/alert-rules/${id}/toggle`, {
        method: 'PATCH',
        body: JSON.stringify({ enabled }),
      });
    },

    /**
     * Test alert rule against recent events
     */
    test: async (ruleId: string, request?: IAlertRuleTestRequest): Promise<IAlertRuleTestResponse> => {
      return apiFetch(`/alert-rules/${ruleId}/test`, {
        method: 'POST',
        body: request ? JSON.stringify(request) : undefined,
      });
    },

    /**
     * Test webhook delivery (Story P1-3.4)
     */
    testWebhook: async (request: IWebhookTestRequest): Promise<IWebhookTestResponse> => {
      return apiFetch('/alert-rules/test-webhook', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },

    /**
     * Get webhook delivery logs (Story P1-3.5)
     */
    getWebhookLogs: async (filters?: IWebhookLogsFilter): Promise<IWebhookLogsResponse> => {
      const params = new URLSearchParams();
      if (filters?.rule_id !== undefined) params.set('rule_id', String(filters.rule_id));
      if (filters?.success !== undefined) params.set('success', String(filters.success));
      if (filters?.offset !== undefined) params.set('offset', String(filters.offset));
      if (filters?.limit !== undefined) params.set('limit', String(filters.limit));
      const queryString = params.toString();
      return apiFetch(`/webhooks/logs${queryString ? `?${queryString}` : ''}`);
    },

    /**
     * Retry a failed webhook delivery (Story P1-3.5)
     */
    retryWebhook: async (logId: number): Promise<IWebhookTestResponse> => {
      return apiFetch(`/webhooks/logs/${logId}/retry`, {
        method: 'POST',
      });
    },

    /**
     * Export webhook logs as CSV (placeholder - not yet implemented in backend)
     */
    exportWebhookLogs: async (filters?: IWebhookLogsFilter): Promise<Blob> => {
      const params = new URLSearchParams();
      if (filters?.rule_id !== undefined) params.set('rule_id', String(filters.rule_id));
      if (filters?.success !== undefined) params.set('success', String(filters.success));
      if (filters?.start_date !== undefined) params.set('start_date', filters.start_date);
      if (filters?.end_date !== undefined) params.set('end_date', filters.end_date);
      const queryString = params.toString();
      const response = await fetch(`${API_BASE_URL}${API_V1_PREFIX}/webhooks/logs/export${queryString ? `?${queryString}` : ''}`, {
        method: 'GET',
        headers: getAuthHeaders(),
      });
      if (!response.ok) {
        throw new ApiError('Failed to export webhook logs', response.status);
      }
      return response.blob();
    },
  },

  notifications: {
    /**
     * List notifications with optional filters
     */
    list: async (filters?: {
      unread_only?: boolean;
      skip?: number;
      limit?: number;
    }): Promise<INotificationListResponse> => {
      const params = new URLSearchParams();
      if (filters?.unread_only) params.set('unread_only', 'true');
      if (filters?.skip !== undefined) params.set('offset', String(filters.skip));
      if (filters?.limit !== undefined) params.set('limit', String(filters.limit));
      const queryString = params.toString();
      return apiFetch(`/notifications${queryString ? `?${queryString}` : ''}`);
    },

    /**
     * Get single notification
     */
    get: async (id: number): Promise<INotification> => {
      return apiFetch(`/notifications/${id}`);
    },

    /**
     * Mark notification as read
     */
    markRead: async (id: number): Promise<IMarkReadResponse> => {
      return apiFetch(`/notifications/${id}/read`, {
        method: 'POST',
      });
    },

    /**
     * Mark all notifications as read
     */
    markAllRead: async (): Promise<IMarkReadResponse> => {
      return apiFetch('/notifications/read-all', {
        method: 'POST',
      });
    },

    /**
     * Delete notification
     */
    delete: async (id: number): Promise<IDeleteNotificationResponse> => {
      return apiFetch(`/notifications/${id}`, {
        method: 'DELETE',
      });
    },

    /**
     * Delete all notifications
     */
    deleteAll: async (): Promise<IBulkDeleteResponse> => {
      return apiFetch('/notifications', {
        method: 'DELETE',
      });
    },

    /**
     * Get unread count
     */
    getUnreadCount: async (): Promise<{ count: number }> => {
      return apiFetch('/notifications/unread-count');
    },
  },

  monitoring: {
    /**
     * Get system health status
     */
    health: async (): Promise<SystemHealth> => {
      return apiFetch('/system/health', { priority: 'low' });
    },

    /**
     * Get system logs
     */
    logs: async (params?: LogsQueryParams): Promise<LogsResponse> => {
      const searchParams = new URLSearchParams();
      if (params?.level) searchParams.set('level', params.level);
      if (params?.source) searchParams.set('source', params.source);
      if (params?.limit !== undefined) searchParams.set('limit', String(params.limit));
      if (params?.offset !== undefined) searchParams.set('offset', String(params.offset));
      if (params?.search) searchParams.set('search', params.search);
      if (params?.start_time) searchParams.set('start_time', params.start_time);
      if (params?.end_time) searchParams.set('end_time', params.end_time);
      const queryString = searchParams.toString();
      return apiFetch(`/logs${queryString ? `?${queryString}` : ''}`, { priority: 'low' });
    },

    /**
     * Get available log files for download
     */
    logFiles: async (): Promise<LogFilesResponse> => {
      return apiFetch('/logs/files');
    },

    /**
     * Get download URL for a log file
     */
    getLogFileUrl: (filename: string): string => {
      return `${API_BASE_URL}${API_V1_PREFIX}/logs/files/${encodeURIComponent(filename)}`;
    },

    /**
     * Download logs as a file
     */
    downloadLogs: async (_params?: LogsQueryParams, source?: string): Promise<Blob> => {
      const filename = source ? `${source}.log` : 'app.log';
      const response = await fetch(`${API_BASE_URL}${API_V1_PREFIX}/logs/files/${encodeURIComponent(filename)}`, {
        method: 'GET',
        headers: getAuthHeaders(),
      });
      if (!response.ok) {
        throw new ApiError('Failed to download logs', response.status);
      }
      return response.blob();
    },
  },

  auth: {
    /**
     * Login with username and password
     * @param request Login credentials
     * @returns Login response with user (tokens are HttpOnly cookies only)
     */
    login: async (request: ILoginRequest): Promise<ILoginResponse> => {
      clearLegacyBrowserTokens();
      return apiFetch<ILoginResponse>('/auth/login', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },

    /**
     * Logout current user
     * @returns Success message
     */
    logout: async (): Promise<IMessageResponse> => {
      clearLegacyBrowserTokens();
      return apiFetch('/auth/logout', {
        method: 'POST',
      });
    },

    /**
     * Get current user profile
     * @returns Current user data
     */
    me: async (): Promise<IUser> => {
      return apiFetch('/auth/me');
    },

    /**
     * Change current user's password
     * @param request Password change request
     * @returns Success message
     */
    changePassword: async (request: IChangePasswordRequest): Promise<IMessageResponse> => {
      return apiFetch('/auth/change-password', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },

    /**
     * Get initial setup status
     * @returns Setup status
     */
    getSetupStatus: async (): Promise<ISetupStatusResponse> => {
      return apiFetch('/auth/setup-status');
    },

    /**
     * Complete initial setup with admin credentials
     * @param request Admin setup request (username, password)
     * @returns Login response with token
     */
    completeSetup: async (request: { username: string; password: string }): Promise<ILoginResponse> => {
      return apiFetch('/auth/setup', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },

    // Session Management (Story P15-2.7)

    /**
     * List all active sessions for current user
     * @returns List of sessions with current session marked
     */
    listSessions: async (): Promise<ISession[]> => {
      return apiFetch('/auth/sessions');
    },

    /**
     * Revoke a specific session
     * @param sessionId Session ID to revoke
     */
    revokeSession: async (sessionId: string): Promise<void> => {
      return apiFetch(`/auth/sessions/${sessionId}`, {
        method: 'DELETE',
      });
    },

    /**
     * Revoke all sessions except current
     * @returns Number of sessions revoked
     */
    revokeAllSessions: async (): Promise<ISessionRevokeResponse> => {
      return apiFetch('/auth/sessions', {
        method: 'DELETE',
      });
    },
  },

  // AI Resilience / Circuit Breakers (Phase A - A.5)
  getAIResilience: async (): Promise<AIResilienceData> => {
    return apiFetch('/system/ai-resilience');
  },

  updateAIResilienceConfig: async (
    provider: string,
    config: CircuitBreakerConfig,
  ): Promise<CircuitBreakerStatus> => {
    return apiFetch(`/system/ai-resilience/${provider}`, {
      method: 'PUT',
      body: JSON.stringify(config),
    });
  },

  resetAICircuitBreaker: async (provider: string): Promise<{ message: string }> => {
    return apiFetch(`/system/ai-resilience/${provider}/reset`, {
      method: 'POST',
    });
  },

  /**
   * Get current hot cameras and top recent entities (with rich filtering support)
   * Uses the AIProcessingCoordinator hot lists surfaced via /system/ai-processing-hot
   */
  getAIProcessingHot: async (params?: {
    limit?: number;
    min_camera_count?: number;
    min_camera_score?: number;
    min_score?: number;
    entity_is_new?: boolean;
    entity_types?: string;
  }): Promise<{
    status: string;
    hot_cameras: HotCamera[];
    top_recent_entities: HotEntity[];
    filters_applied: Record<string, unknown>;
  }> => {
    const query = new URLSearchParams();
    if (params) {
      Object.entries(params).forEach(([key, value]) => {
        if (value !== undefined && value !== null) {
          query.set(key, String(value));
        }
      });
    }
    const qs = query.toString();
    return apiFetch(`/system/ai-processing-hot${qs ? `?${qs}` : ''}`);
  },

  /**
   * Get recent AI processing activity records (rich per-event data from the coordinator ring buffer).
   * Uses the dedicated /system/ai-processing-recent endpoint.
   */
  getAIProcessingRecent: async (params?: {
    limit?: number;
  }): Promise<{
    status: string;
    recent_activity: AIProcessingRecord[];
    count: number;
    limit: number;
  }> => {
    const query = new URLSearchParams();
    if (params?.limit) query.set('limit', String(params.limit));
    const qs = query.toString();
    return apiFetch(`/system/ai-processing-recent${qs ? `?${qs}` : ''}`);
  },

  /**
   * Get AI cost & token usage trends over time.
   * Uses the new /system/ai-cost-trends endpoint.
   */
  getAICostTrends: async (params?: {
    days_back?: number;
    bucket?: 'day' | 'hour';
  }): Promise<{
    status: string;
    trends: Array<{
      bucket: string;
      calls: number;
      total_cost: number;
      total_tokens: number;
      avg_response_time_ms: number | null;
    }>;
    count: number;
    days_back: number;
    bucket: string;
  }> => {
    const query = new URLSearchParams();
    if (params?.days_back) query.set('days_back', String(params.days_back));
    if (params?.bucket) query.set('bucket', params.bucket);
    const qs = query.toString();
    return apiFetch(`/system/ai-cost-trends${qs ? `?${qs}` : ''}`);
  },

  // User Management (Story P15-2.3)
  users: {
    /**
     * Create a new user (admin only)
     * @param request User creation request
     * @returns Created user with temporary password
     */
    create: async (request: IUserCreate): Promise<IUserCreateResponse> => {
      return apiFetch('/users', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },

    /**
     * List all users (admin only)
     * @returns List of all users
     */
    list: async (): Promise<IUser[]> => {
      return apiFetch('/users');
    },

    /**
     * Get a specific user by ID (admin only)
     * @param userId User ID
     * @returns User details
     */
    get: async (userId: string): Promise<IUser> => {
      return apiFetch(`/users/${userId}`);
    },

    /**
     * Update a user (admin only)
     * @param userId User ID
     * @param request Update request
     * @returns Updated user
     */
    update: async (userId: string, request: IUserUpdate): Promise<IUser> => {
      return apiFetch(`/users/${userId}`, {
        method: 'PUT',
        body: JSON.stringify(request),
      });
    },

    /**
     * Delete a user (admin only)
     * @param userId User ID
     */
    delete: async (userId: string): Promise<void> => {
      return apiFetch(`/users/${userId}`, {
        method: 'DELETE',
      });
    },

    /**
     * Reset a user's password (admin only)
     * @param userId User ID
     * @returns New temporary password and expiry
     */
    resetPassword: async (userId: string): Promise<IPasswordResetResponse> => {
      return apiFetch(`/users/${userId}/reset`, {
        method: 'POST',
      });
    },
  },

  backup: {
    /**
     * Create a new backup
     * @param options Optional backup configuration
     * @returns Backup creation result
     */
    create: async (options?: IBackupOptions): Promise<IBackupResponse> => {
      return apiFetch('/system/backup', {
        method: 'POST',
        body: JSON.stringify(options || {}),
      });
    },

    /**
     * List all available backups
     * @returns List of backup files with metadata
     */
    list: async (): Promise<IBackupListResponse> => {
      return apiFetch('/system/backup/list');
    },

    /**
     * Validate a backup file before restore
     * @param file File object to validate
     * @returns Validation result with backup metadata
     */
    validate: async (file: File): Promise<IValidationResponse> => {
      // Upload file for validation
      const formData = new FormData();
      formData.append('file', file);
      const response = await fetch(`${API_BASE_URL}${API_V1_PREFIX}/system/backup/validate`, {
        method: 'POST',
        headers: getAuthHeaders(),
        body: formData,
      });
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}));
        throw new ApiError(errorData.detail || 'Validation failed', response.status);
      }
      return response.json();
    },

    /**
     * Restore from a backup file
     * @param file File object to restore from
     * @param options Optional restore configuration
     * @returns Restore result
     */
    restore: async (file: File, options?: IRestoreOptions): Promise<IRestoreResponse> => {
      // Upload file for restore
      const formData = new FormData();
      formData.append('file', file);
      if (options?.restore_database !== undefined) {
        formData.append('restore_database', String(options.restore_database));
      }
      if (options?.restore_thumbnails !== undefined) {
        formData.append('restore_thumbnails', String(options.restore_thumbnails));
      }
      if (options?.restore_settings !== undefined) {
        formData.append('restore_settings', String(options.restore_settings));
      }
      const response = await fetch(`${API_BASE_URL}${API_V1_PREFIX}/system/restore`, {
        method: 'POST',
        headers: getAuthHeaders(),
        body: formData,
      });
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}));
        throw new ApiError(errorData.detail || 'Restore failed', response.status);
      }
      return response.json();
    },

    /**
     * Delete a backup file
     * @param filename Name of backup file to delete
     * @returns Deletion result
     */
    delete: async (filename: string): Promise<{ success: boolean; message: string }> => {
      return apiFetch(`/system/backup/${encodeURIComponent(filename)}`, {
        method: 'DELETE',
      });
    },

    /**
     * Get download URL for a backup file
     * @param filename Name of backup file
     * @returns Download URL
     */
    getDownloadUrl: (filename: string): string => {
      return `${API_BASE_URL}${API_V1_PREFIX}/system/backup/${encodeURIComponent(filename)}/download`;
    },

    /**
     * Download a backup file as blob
     * @param filename Name of backup file
     * @returns Backup file blob
     */
    download: async (filename: string): Promise<Blob> => {
      const response = await fetch(`${API_BASE_URL}${API_V1_PREFIX}/system/backup/${encodeURIComponent(filename)}/download`, {
        method: 'GET',
        headers: getAuthHeaders(),
      });
      if (!response.ok) {
        throw new ApiError('Failed to download backup', response.status);
      }
      return response.blob();
    },
  },

  discovery: {
    /**
     * Start network camera discovery (ONVIF WS-Discovery)
     * @returns Discovery results with found devices
     */
    start: async (): Promise<IDiscoveryResponse> => {
      return apiFetch('/cameras/discover', {
        method: 'POST',
      });
    },

    /**
     * Check if ONVIF discovery is available (WSDiscovery installed)
     * @returns Discovery availability status
     */
    status: async (): Promise<IDiscoveryStatusResponse> => {
      return apiFetch('/cameras/discover/status');
    },

    /**
     * Get detailed device information via ONVIF
     * @param endpointUrl ONVIF device endpoint URL
     * @param username Optional auth username
     * @param password Optional auth password
     * @returns Detailed device info with stream profiles
     */
    getDeviceDetails: async (
      endpointUrl: string,
      username?: string,
      password?: string
    ): Promise<IDeviceDetailsResponse> => {
      return apiFetch('/cameras/discover/device', {
        method: 'POST',
        body: JSON.stringify({
          endpoint_url: endpointUrl,
          username,
          password,
        }),
      });
    },

    /**
     * Test RTSP connection with credentials
     * @param rtspUrl RTSP URL to test
     * @param username Optional auth username
     * @param password Optional auth password
     * @returns Connection test result with stream metadata
     */
    testConnection: async (
      rtspUrl: string,
      username?: string,
      password?: string
    ): Promise<ITestConnectionResponse> => {
      return apiFetch('/cameras/discover/test', {
        method: 'POST',
        body: JSON.stringify({
          rtsp_url: rtspUrl,
          username,
          password,
        }),
      });
    },

    /**
     * Import discovered camera (creates a new camera)
     * @param options Camera configuration for import
     * @returns Created camera
     */
    importCamera: async (
      options: {
        name: string;
        rtsp_url: string;
        username?: string;
        password?: string;
        enable_motion_detection?: boolean;
      }
    ): Promise<ICamera> => {
      // Import uses the standard camera create endpoint
      return apiFetch('/cameras', {
        method: 'POST',
        body: JSON.stringify({
          name: options.name,
          rtsp_url: options.rtsp_url,
          username: options.username,
          password: options.password,
          source_type: 'rtsp',
          enabled: true,
          motion_detection_enabled: options.enable_motion_detection ?? true,
        }),
      });
    },
  },

  protect: {
    /**
     * Get all UniFi Protect controllers
     * @returns List of configured controllers
     */
    listControllers: async (): Promise<Array<{
      id: string;
      name: string;
      host: string;
      port: number;
      use_ssl: boolean;
      verify_ssl: boolean;
      enabled: boolean;
      is_connected: boolean;
      last_connected_at: string | null;
      last_error: string | null;
      connection_error: string | null;
      camera_count: number;
      created_at: string;
      updated_at: string | null;
    }>> => {
      const response = await apiFetch<{ data: Array<{
        id: string;
        name: string;
        host: string;
        port: number;
        use_ssl: boolean;
        verify_ssl: boolean;
        enabled: boolean;
        is_connected: boolean;
        last_connected_at: string | null;
        last_error: string | null;
        connection_error: string | null;
        camera_count: number;
        created_at: string;
        updated_at: string | null;
      }> }>('/protect/controllers');
      return response.data;
    },

    /**
     * Get single controller by ID
     * @param id Controller ID
     * @returns Controller details
     */
    getController: async (id: string): Promise<{
      id: string;
      name: string;
      host: string;
      port: number;
      use_ssl: boolean;
      verify_ssl: boolean;
      enabled: boolean;
      is_connected: boolean;
      last_connected_at: string | null;
      last_error: string | null;
      connection_error: string | null;
      camera_count: number;
      created_at: string;
      updated_at: string | null;
    }> => {
      const response = await apiFetch<{ data: {
        id: string;
        name: string;
        host: string;
        port: number;
        use_ssl: boolean;
        verify_ssl: boolean;
        enabled: boolean;
        is_connected: boolean;
        last_connected_at: string | null;
        last_error: string | null;
        connection_error: string | null;
        camera_count: number;
        created_at: string;
        updated_at: string | null;
      } }>(`/protect/controllers/${id}`);
      return response.data;
    },

    /**
     * Create new UniFi Protect controller
     * @param data Controller configuration
     * @returns Created controller
     */
    createController: async (data: {
      name: string;
      host: string;
      port?: number;
      username: string;
      password: string;
      use_ssl?: boolean;
      verify_ssl?: boolean;
      enabled?: boolean;
    }): Promise<{
      id: string;
      name: string;
      host: string;
      port: number;
      use_ssl: boolean;
      verify_ssl: boolean;
      enabled: boolean;
      is_connected: boolean;
      last_connected_at: string | null;
      last_error: string | null;
      connection_error: string | null;
      camera_count: number;
      created_at: string;
      updated_at: string | null;
    }> => {
      const response = await apiFetch<{ data: {
        id: string;
        name: string;
        host: string;
        port: number;
        use_ssl: boolean;
        verify_ssl: boolean;
        enabled: boolean;
        is_connected: boolean;
        last_connected_at: string | null;
        last_error: string | null;
        connection_error: string | null;
        camera_count: number;
        created_at: string;
        updated_at: string | null;
      } }>('/protect/controllers', {
        method: 'POST',
        body: JSON.stringify(data),
      });
      return response.data;
    },

    /**
     * Update existing UniFi Protect controller
     * @param id Controller ID
     * @param data Updated configuration
     * @returns Updated controller
     */
    updateController: async (id: string, data: {
      name?: string;
      host?: string;
      port?: number;
      username?: string;
      password?: string;
      use_ssl?: boolean;
      verify_ssl?: boolean;
      enabled?: boolean;
    }): Promise<{
      id: string;
      name: string;
      host: string;
      port: number;
      use_ssl: boolean;
      verify_ssl: boolean;
      enabled: boolean;
      is_connected: boolean;
      last_connected_at: string | null;
      last_error: string | null;
      connection_error: string | null;
      camera_count: number;
      created_at: string;
      updated_at: string | null;
    }> => {
      const response = await apiFetch<{ data: {
        id: string;
        name: string;
        host: string;
        port: number;
        use_ssl: boolean;
        verify_ssl: boolean;
        enabled: boolean;
        is_connected: boolean;
        last_connected_at: string | null;
        last_error: string | null;
        connection_error: string | null;
        camera_count: number;
        created_at: string;
        updated_at: string | null;
      } }>(`/protect/controllers/${id}`, {
        method: 'PUT',
        body: JSON.stringify(data),
      });
      return response.data;
    },

    /**
     * Delete UniFi Protect controller
     * @param id Controller ID
     * @returns Deletion confirmation
     */
    deleteController: async (id: string): Promise<{ deleted: boolean }> => {
      const response = await apiFetch<{ data: { deleted: boolean } }>(`/protect/controllers/${id}`, {
        method: 'DELETE',
      });
      return response.data;
    },

    /**
     * Test connection to a Protect controller (before saving)
     * @param data Connection parameters
     * @returns Test result
     */
    testConnection: async (data: {
      host: string;
      port?: number;
      username: string;
      password: string;
      use_ssl?: boolean;
      verify_ssl?: boolean;
    }): Promise<{
      data: {
        success: boolean;
        message: string;
        firmware_version?: string;
        camera_count?: number;
      };
      meta: { request_id: string };
    }> => {
      return apiFetch('/protect/controllers/test', {
        method: 'POST',
        body: JSON.stringify(data),
      });
    },

    /**
     * Test connection to an existing controller using stored credentials (Story P2-1.2)
     * @param id Controller ID
     * @returns Test result
     */
    testExistingController: async (id: string): Promise<{
      data: {
        success: boolean;
        message: string;
        firmware_version?: string;
        camera_count?: number;
      };
      meta: { request_id: string };
    }> => {
      return apiFetch(`/protect/controllers/${id}/test`, {
        method: 'POST',
      });
    },

    /**
     * Discover cameras from a Protect controller
     * @param id Controller ID
     * @returns List of discovered cameras
     */
    discoverCameras: async (id: string): Promise<ProtectDiscoveredCamera[]> => {
      const response = await apiFetch<{ data: ProtectDiscoveredCamera[] }>(`/protect/controllers/${id}/cameras`);
      return response.data;
    },

    /**
     * Enable a Protect camera for AI processing
     * @param controllerId Controller ID
     * @param protectCameraId Protect camera ID
     * @returns Updated camera info
     */
    enableCamera: async (controllerId: string, protectCameraId: string): Promise<{
      protect_camera_id: string;
      name: string;
      is_enabled_for_ai: boolean;
      smart_detection_types: string[];
    }> => {
      const response = await apiFetch<{ data: {
        protect_camera_id: string;
        name: string;
        is_enabled_for_ai: boolean;
        smart_detection_types: string[];
      } }>(`/protect/controllers/${controllerId}/cameras/${protectCameraId}/enable`, {
        method: 'POST',
      });
      return response.data;
    },

    /**
     * Disable a Protect camera for AI processing
     * @param controllerId Controller ID
     * @param protectCameraId Protect camera ID
     * @returns Updated camera info
     */
    disableCamera: async (controllerId: string, protectCameraId: string): Promise<{
      protect_camera_id: string;
      is_enabled_for_ai: boolean;
    }> => {
      const response = await apiFetch<{ data: {
        protect_camera_id: string;
        is_enabled_for_ai: boolean;
      } }>(`/protect/controllers/${controllerId}/cameras/${protectCameraId}/disable`, {
        method: 'POST',
      });
      return response.data;
    },

    /**
     * Update event filters for a Protect camera
     * @param controllerId Controller ID
     * @param protectCameraId Protect camera ID
     * @param filters Event types to enable
     * @returns Updated camera info
     */
    updateEventFilters: async (
      controllerId: string,
      protectCameraId: string,
      filters: string[]
    ): Promise<{
      protect_camera_id: string;
      name: string;
      smart_detection_types: string[];
      is_enabled_for_ai: boolean;
    }> => {
      const response = await apiFetch<{ data: {
        protect_camera_id: string;
        name: string;
        smart_detection_types: string[];
        is_enabled_for_ai: boolean;
      } }>(`/protect/controllers/${controllerId}/cameras/${protectCameraId}/filters`, {
        method: 'PUT',
        body: JSON.stringify({ smart_detection_types: filters }),
      });
      return response.data;
    },

    /**
     * Get the stored stream override and resolved stream config for an
     * enabled Protect camera (#691 Phase 3)
     * @param controllerId Controller ID
     * @param protectCameraId Protect camera ID
     */
    getCameraStreamConfig: async (
      controllerId: string,
      protectCameraId: string
    ): Promise<ProtectCameraStreamConfigData> => {
      const response = await apiFetch<{ data: ProtectCameraStreamConfigData }>(
        `/protect/controllers/${encodeURIComponent(controllerId)}/cameras/${encodeURIComponent(protectCameraId)}/stream-config`
      );
      return response.data;
    },

    /**
     * Replace the per-camera stream override (admin only, #691 Phase 3).
     * `null` or `{}` clears it so the camera inherits every global default.
     * Applies without restarting capture.
     * @param controllerId Controller ID
     * @param protectCameraId Protect camera ID
     * @param streamConfig Override to store, or null to inherit
     */
    updateCameraStreamConfig: async (
      controllerId: string,
      protectCameraId: string,
      streamConfig: CameraStreamConfig | null
    ): Promise<ProtectCameraStreamConfigData> => {
      const response = await apiFetch<{ data: ProtectCameraStreamConfigData }>(
        `/protect/controllers/${encodeURIComponent(controllerId)}/cameras/${encodeURIComponent(protectCameraId)}/stream-config`,
        {
          method: 'PUT',
          body: JSON.stringify({ stream_config: streamConfig }),
        }
      );
      return response.data;
    },
  },

  // ============================================================================
  // MQTT Integration (Story P4-2)
  // ============================================================================
  mqtt: {
    /**
     * Get MQTT configuration
     * @returns Current MQTT configuration
     */
    getConfig: async (): Promise<MQTTConfigResponse> => {
      return apiFetch('/integrations/mqtt/config');
    },

    /**
     * Update MQTT configuration
     * @param config Updated configuration values
     * @returns Updated MQTT configuration
     */
    updateConfig: async (config: MQTTConfigUpdate): Promise<MQTTConfigResponse> => {
      return apiFetch('/integrations/mqtt/config', {
        method: 'PUT',
        body: JSON.stringify(config),
      });
    },

    /**
     * Get MQTT connection status
     * @returns Current connection status
     */
    getStatus: async (): Promise<MQTTStatusResponse> => {
      return apiFetch('/integrations/mqtt/status');
    },

    /**
     * Test MQTT connection
     * @param request Test connection parameters
     * @returns Test result
     */
    testConnection: async (request: MQTTTestRequest): Promise<MQTTTestResponse> => {
      return apiFetch('/integrations/mqtt/test', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },

    /**
     * Connect to MQTT broker
     * @returns Connection result
     */
    connect: async (): Promise<{ success: boolean; message: string }> => {
      return apiFetch('/integrations/mqtt/connect', {
        method: 'POST',
      });
    },

    /**
     * Disconnect from MQTT broker
     * @returns Disconnection result
     */
    disconnect: async (): Promise<{ success: boolean; message: string }> => {
      return apiFetch('/integrations/mqtt/disconnect', {
        method: 'POST',
      });
    },

    /**
     * Publish Home Assistant discovery config
     * @returns Discovery publish result
     */
    publishDiscovery: async (): Promise<MQTTPublishDiscoveryResponse> => {
      return apiFetch('/integrations/mqtt/publish-discovery', {
        method: 'POST',
      });
    },

    /**
     * Send a test message to MQTT broker
     * @returns Test message result with topic
     */
    sendTestMessage: async (): Promise<MQTTTestMessageResponse> => {
      return apiFetch('/integrations/mqtt/test-message', {
        method: 'POST',
      });
    },
  },

  // ============================================================================
  // SMTP Email Settings (Story P16-1.7)
  // ============================================================================
  smtp: {
    /**
     * Get SMTP configuration
     * @returns Current SMTP settings
     */
    getSettings: async (): Promise<SMTPSettingsResponse> => {
      return apiFetch('/system/smtp/settings');
    },

    /**
     * Update SMTP configuration
     * @param settings SMTP settings to update
     * @returns Updated SMTP settings
     */
    updateSettings: async (settings: SMTPSettingsUpdate): Promise<SMTPSettingsResponse> => {
      return apiFetch('/system/smtp/settings', {
        method: 'PUT',
        body: JSON.stringify(settings),
      });
    },

    /**
     * Test SMTP connection
     * @returns Test result with success/failure message
     */
    testConnection: async (): Promise<SMTPTestResponse> => {
      return apiFetch('/system/smtp/test', {
        method: 'POST',
      });
    },
  },

  // ============================================================================
  // HomeKit Integration (Story P4-6, P5-1, P7-1)
  // ============================================================================
  homekit: {
    /**
     * Get HomeKit bridge status
     * @returns Current HomeKit status including pairing info
     */
    getStatus: async (): Promise<{
      enabled: boolean;
      running: boolean;
      paired: boolean;
      accessory_count: number;
      bridge_name: string;
      setup_code: string | null;
      qr_code_data: string | null;
      port: number;
      error: string | null;
      available: boolean;
    }> => {
      return apiFetch('/homekit/status');
    },

    /**
     * Enable or disable HomeKit integration
     * @param enabled Whether to enable HomeKit
     * @returns Updated status
     */
    setEnabled: async (enabled: boolean): Promise<{
      enabled: boolean;
      running: boolean;
      paired: boolean;
      accessory_count: number;
      bridge_name: string;
      setup_code: string | null;
      qr_code_data: string | null;
      port: number;
      error: string | null;
      available: boolean;
    }> => {
      // Backend has separate /enable and /disable endpoints
      const endpoint = enabled ? '/homekit/enable' : '/homekit/disable';
      return apiFetch(endpoint, {
        method: 'POST',
      });
    },

    /**
     * Reset HomeKit pairing (generates new setup code)
     * @returns New setup code
     */
    resetPairing: async (): Promise<{
      success: boolean;
      message: string;
      new_setup_code: string | null;
    }> => {
      return apiFetch('/homekit/reset', {
        method: 'POST',
      });
    },

    /**
     * Get HomeKit pairings (Story P5-1.8)
     * @returns List of paired devices
     */
    getPairings: async (): Promise<{
      pairings: Array<{
        pairing_id: string;
        is_admin: boolean;
        permissions: number;
      }>;
      count: number;
    }> => {
      return apiFetch('/homekit/pairings');
    },

    /**
     * Remove a specific HomeKit pairing (Story P5-1.8)
     * @param pairingId The pairing ID to remove
     * @returns Removal result
     */
    removePairing: async (pairingId: string): Promise<{
      success: boolean;
      message: string;
      pairing_id: string;
    }> => {
      return apiFetch(`/homekit/pairings/${encodeURIComponent(pairingId)}`, {
        method: 'DELETE',
      });
    },

    /**
     * Get HomeKit diagnostics (Story P7-1.1, P7-1.4)
     * @returns Diagnostic information for troubleshooting
     */
    getDiagnostics: async (): Promise<{
      bridge_running: boolean;
      mdns_advertising: boolean;
      network_binding: { ip: string; port: number; interface?: string | null } | null;
      connected_clients: number;
      last_event_delivery: {
        camera_id: string;
        camera_name?: string | null;  // Story P7-1.4
        sensor_type: string;
        timestamp: string;
        delivered: boolean;
      } | null;
      sensor_deliveries: Array<{  // Story P7-1.4 AC3
        camera_id: string;
        camera_name?: string | null;
        sensor_type: string;
        timestamp: string;
        delivered: boolean;
      }>;
      recent_logs: Array<{
        timestamp: string;
        level: string;
        category: string;
        message: string;
        details?: Record<string, unknown>;
      }>;
      warnings: string[];
      errors: string[];
    }> => {
      return apiFetch('/homekit/diagnostics');
    },

    /**
     * Test HomeKit connectivity (Story P7-1.2)
     * @returns Connectivity test results including mDNS visibility and port accessibility
     */
    testConnectivity: async (): Promise<{
      mdns_visible: boolean;
      discovered_as: string | null;
      port_accessible: boolean;
      network_binding: { ip: string; port: number; interface?: string | null } | null;
      firewall_issues: string[];
      recommendations: string[];
      test_duration_ms: number;
    }> => {
      return apiFetch('/homekit/test-connectivity', {
        method: 'POST',
      });
    },

    /**
     * Trigger a test HomeKit event for debugging (Story P7-1.3)
     * @param request Contains camera_id and event_type to trigger
     * @returns Test event result with delivery confirmation
     */
    testEvent: async (request: {
      camera_id: string;
      event_type: 'motion' | 'occupancy' | 'vehicle' | 'animal' | 'package' | 'doorbell';
    }): Promise<{
      success: boolean;
      message: string;
      camera_id: string;
      event_type: string;
      sensor_name: string | null;
      delivered_to_clients: number;
      timestamp: string;
    }> => {
      return apiFetch('/homekit/test-event', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },

    /**
     * Test camera stream capability for HomeKit (Story P7-3.3)
     * @param cameraId Camera ID to test
     * @returns Stream test results with RTSP/ffmpeg status and sanitized command
     */
    testCameraStream: async (cameraId: string): Promise<{
      success: boolean;
      rtsp_accessible: boolean;
      ffmpeg_compatible: boolean;
      source_resolution: string | null;
      source_fps: number | null;
      source_codec: string | null;
      target_resolution: string | null;
      target_fps: number | null;
      target_bitrate: number | null;
      estimated_latency_ms: number | null;
      ffmpeg_command: string | null;
      error: string | null;
      test_duration_ms: number;
    }> => {
      return apiFetch(`/homekit/cameras/${encodeURIComponent(cameraId)}/test-stream`, {
        method: 'POST',
      });
    },
  },

  // ============================================================================
  // Entity Management (Story P4-3.6)
  // ============================================================================
  entities: {
    /**
     * Get all recognized entities with pagination and filtering
     * @param params Query parameters (limit, offset, entity_type, named_only, search)
     * @returns List of entities with total count
     */
    list: async (params?: {
      limit?: number;
      offset?: number;
      entity_type?: 'person' | 'vehicle' | 'unknown';
      named_only?: boolean;
      search?: string;
    }): Promise<{
      entities: Array<{
        id: string;
        entity_type: string;
        name: string | null;
        thumbnail_path: string | null;
        first_seen_at: string;
        last_seen_at: string;
        occurrence_count: number;
        vehicle_color?: string | null;
        vehicle_make?: string | null;
        vehicle_model?: string | null;
        vehicle_signature?: string | null;
      }>;
      total: number;
    }> => {
      const searchParams = new URLSearchParams();
      if (params?.limit) searchParams.set('limit', String(params.limit));
      if (params?.offset) searchParams.set('offset', String(params.offset));
      if (params?.entity_type) searchParams.set('entity_type', params.entity_type);
      if (params?.named_only) searchParams.set('named_only', 'true');
      if (params?.search) searchParams.set('search', params.search);

      const queryString = searchParams.toString();
      return apiFetch(`/context/entities${queryString ? `?${queryString}` : ''}`);
    },

    /**
     * Get a single entity by ID
     * @param id Entity ID
     * @returns Entity details with recent events
     */
    get: async (id: string): Promise<{
      id: string;
      entity_type: string;
      name: string | null;
      notes: string | null;
      is_vip: boolean;
      is_blocked: boolean;
      thumbnail_path: string | null;
      first_seen_at: string;
      last_seen_at: string;
      occurrence_count: number;
      vehicle_color?: string | null;
      vehicle_make?: string | null;
      vehicle_model?: string | null;
      vehicle_signature?: string | null;
      created_at?: string;
      updated_at?: string;
      recent_events: Array<{
        id: string;
        timestamp: string;
        description: string;
        thumbnail_url: string | null;
        camera_id: string;
        similarity_score: number;
      }>;
    }> => {
      return apiFetch(`/context/entities/${encodeURIComponent(id)}`);
    },

    /**
     * Update entity (assign name or type)
     * @param id Entity ID
     * @param data Updated entity data
     * @returns Updated entity
     */
    update: async (id: string, data: {
      name?: string | null;
      entity_type?: 'person' | 'vehicle' | 'unknown';
      is_vip?: boolean;
      is_blocked?: boolean;
      notes?: string | null;
    }): Promise<{
      id: string;
      entity_type: string;
      name: string | null;
      notes: string | null;
      is_vip: boolean;
      is_blocked: boolean;
      first_seen_at: string;
      last_seen_at: string;
      occurrence_count: number;
    }> => {
      return apiFetch(`/context/entities/${encodeURIComponent(id)}`, {
        method: 'PUT',
        body: JSON.stringify(data),
      });
    },

    /**
     * Licence-plate status (no plate data). Used to show or hide plate UI.
     */
    plateStatus: async (): Promise<{
      enabled: boolean;
      salt_configured: boolean;
      active: boolean;
    }> => {
      return apiFetch('/context/plates/status');
    },

    /**
     * Saved-plate records for a vehicle (ids only; never plate text or hash).
     */
    listPlates: async (
      entityId: string
    ): Promise<{ entity_id: string; plates: Array<{ id: string; entity_id: string; usable: boolean }> }> => {
      return apiFetch(`/context/entities/${encodeURIComponent(entityId)}/plates`);
    },

    /**
     * Save a plate on a vehicle. The server hashes it at once.
     * The value is only placed in the request body, never a URL.
     */
    addPlate: async (entityId: string, plate: string): Promise<{ status: string }> => {
      return apiFetch(`/context/entities/${encodeURIComponent(entityId)}/plates`, {
        method: 'POST',
        body: JSON.stringify({ plate }),
      });
    },

    /**
     * Remove one saved plate from a vehicle.
     */
    removePlate: async (entityId: string, plateId: string): Promise<{ deleted_count: number }> => {
      return apiFetch(
        `/context/entities/${encodeURIComponent(entityId)}/plates/${encodeURIComponent(plateId)}`,
        { method: 'DELETE' }
      );
    },

    /**
     * Reference gallery crops enrolled for an entity (newest first).
     */
    listGallery: async (entityId: string): Promise<IEntityGalleryResponse> => {
      return apiFetch(`/context/entities/${encodeURIComponent(entityId)}/gallery`);
    },

    /**
     * Upload a face photo (JPEG/PNG/WebP, max 10 MB) as a reference for a person.
     * The server rejects photos with no clear face or more than one face.
     */
    uploadGalleryPhoto: async (
      entityId: string,
      file: File
    ): Promise<IEntityGalleryEnrollResponse> => {
      const formData = new FormData();
      formData.append('file', file);
      // No Content-Type header: the browser sets multipart with the boundary.
      // Cookie session; refresh once on 401 like apiFetch.
      const url = `${API_BASE_URL}${API_V1_PREFIX}/context/entities/${encodeURIComponent(entityId)}/gallery/upload`;
      const send = () =>
        fetch(url, {
          method: 'POST',
          headers: getAuthHeaders(),
          body: formData,
          credentials: 'include',
        });
      let response = await send();
      if (response.status === 401) {
        const refreshed = await fetch(`${API_BASE_URL}${API_V1_PREFIX}/auth/refresh`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'include',
        });
        if (refreshed.ok) {
          response = await send();
        }
      }
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        const described = describeHttpError(response.status, response.statusText, data);
        throw new ApiError(described.message, response.status, data, described.errorCode);
      }
      return data as IEntityGalleryEnrollResponse;
    },

    /**
     * Remove one reference crop from an entity's gallery.
     */
    deleteGalleryItem: async (
      entityId: string,
      itemId: string
    ): Promise<{ deleted_count: number }> => {
      return apiFetch(
        `/context/entities/${encodeURIComponent(entityId)}/gallery/${encodeURIComponent(itemId)}`,
        { method: 'DELETE' }
      );
    },

    /**
     * Remove every reference crop of an entity (admin only).
     */
    resetGallery: async (entityId: string): Promise<{ deleted_count: number }> => {
      return apiFetch(`/context/entities/${encodeURIComponent(entityId)}/gallery`, {
        method: 'DELETE',
      });
    },

    /**
     * Same-origin URL of a gallery crop. Served with the session cookie, so it
     * works directly in an <img> tag.
     */
    galleryCropUrl: (entityId: string, itemId: string): string => {
      return `${API_BASE_URL}${API_V1_PREFIX}/context/entities/${encodeURIComponent(entityId)}/gallery/${encodeURIComponent(itemId)}/crop`;
    },

    /**
     * Delete entity
     * @param id Entity ID
     * @returns Deletion confirmation
     */
    delete: async (id: string): Promise<{ message: string }> => {
      return apiFetch(`/context/entities/${encodeURIComponent(id)}`, {
        method: 'DELETE',
      });
    },

    /**
     * Create a new entity manually (Story P10-4.2)
     * @param data Entity creation data
     * @returns Created entity
     */
    create: async (data: {
      entity_type: 'person' | 'vehicle' | 'unknown';
      name?: string | null;
      notes?: string | null;
      is_vip?: boolean;
      is_blocked?: boolean;
      vehicle_color?: string | null;
      vehicle_make?: string | null;
      vehicle_model?: string | null;
      reference_image?: string | null;
    }): Promise<{
      id: string;
      entity_type: string;
      name: string | null;
      notes: string | null;
      thumbnail_path: string | null;
      first_seen_at: string;
      last_seen_at: string;
      occurrence_count: number;
      is_vip: boolean;
      is_blocked: boolean;
      vehicle_color: string | null;
      vehicle_make: string | null;
      vehicle_model: string | null;
      vehicle_signature: string | null;
      created_at: string;
      updated_at: string;
    }> => {
      return apiFetch('/context/entities', {
        method: 'POST',
        body: JSON.stringify(data),
      });
    },

    /**
     * Merge two entities (Story P4-3.6)
     * @param sourceId Source entity ID (will be merged into target)
     * @param targetId Target entity ID (will remain)
     * @returns Merged entity
     */
    merge: async (sourceId: string, targetId: string): Promise<{
      merged_entity: {
        id: string;
        entity_type: string;
        name: string | null;
        first_seen_at: string;
        last_seen_at: string;
        occurrence_count: number;
      };
      message: string;
    }> => {
      return apiFetch(`/context/entities/${encodeURIComponent(sourceId)}/merge`, {
        method: 'POST',
        body: JSON.stringify({ target_id: targetId }),
      });
    },

    /**
     * Get alert rules targeting a specific entity (Story P12-1.5)
     * @param entityId Entity ID
     * @returns Alert rules targeting this entity
     */
    getAlertRules: async (entityId: string): Promise<{
      rules: Array<{
        id: string;
        name: string;
        is_enabled: boolean;
        entity_match_mode: string;
        cooldown_minutes: number;
        last_triggered_at: string | null;
        trigger_count: number;
        created_at: string;
      }>;
      total: number;
    }> => {
      return apiFetch(`/context/entities/${encodeURIComponent(entityId)}/alert-rules`);
    },
  },

  // ============================================================================
  // Entity Reprocessing (Epic P13-3)
  // ============================================================================
  reprocessing: {
    /**
     * Estimate how many events would be reprocessed
     * @param filters Optional filters for reprocessing
     * @returns Estimated event count
     */
    estimate: async (filters?: ReprocessingFilters): Promise<ReprocessingEstimate> => {
      return apiFetch('/events/reprocess-entities/estimate', {
        method: 'POST',
        body: JSON.stringify(filters || {}),
      });
    },

    /**
     * Start entity reprocessing job
     * @param filters Optional filters for reprocessing
     * @returns Created job
     */
    start: async (filters?: ReprocessingFilters): Promise<ReprocessingJob> => {
      return apiFetch('/events/reprocess-entities', {
        method: 'POST',
        body: JSON.stringify(filters || {}),
      });
    },

    /**
     * Get current reprocessing job status
     * @returns Current job or null
     */
    getStatus: async (): Promise<ReprocessingJob | null> => {
      return apiFetch('/events/reprocess-entities');
    },

    /**
     * Cancel current reprocessing job
     * @returns Cancelled job
     */
    cancel: async (): Promise<ReprocessingJob> => {
      return apiFetch('/events/reprocess-entities', {
        method: 'DELETE',
      });
    },
  },

  // ============================================================================
  // Push Notifications (Story P4-1)
  // ============================================================================
  push: {
    /**
     * Get VAPID public key for push subscription
     * @returns VAPID public key
     */
    getVapidPublicKey: async (): Promise<{
      public_key: string;
    }> => {
      return apiFetch('/push/vapid-public-key');
    },

    /**
     * Subscribe to push notifications
     * @param subscription Push subscription data
     * @returns Subscription confirmation with id, endpoint, and created_at
     */
    subscribe: async (subscription: {
      endpoint: string;
      keys: {
        p256dh: string;
        auth: string;
      };
      user_agent?: string;
    }): Promise<{
      id: string;
      endpoint: string;
      created_at: string;
    }> => {
      return apiFetch('/push/subscribe', {
        method: 'POST',
        body: JSON.stringify(subscription),
      });
    },

    /**
     * Unsubscribe from push notifications
     * @param endpoint Push subscription endpoint
     * @returns void (204 No Content)
     */
    unsubscribe: async (endpoint: string): Promise<void> => {
      await apiFetch('/push/subscribe', {
        method: 'DELETE',
        body: JSON.stringify({ endpoint }),
      });
    },

    /**
     * List all push subscriptions
     * @returns List of subscriptions
     */
    listSubscriptions: async (): Promise<{
      subscriptions: Array<{
        id: string;
        device_name: string | null;
        created_at: string;
        last_used_at: string | null;
      }>;
    }> => {
      return apiFetch('/push/subscriptions');
    },

    /**
     * Delete a push subscription by ID
     * @param id Subscription ID
     * @returns Deletion confirmation
     */
    deleteSubscription: async (id: string): Promise<{
      success: boolean;
      message: string;
    }> => {
      return apiFetch(`/push/subscriptions/${encodeURIComponent(id)}`, {
        method: 'DELETE',
      });
    },

    /**
     * Test push notification delivery
     * @returns Test result
     */
    testNotification: async (): Promise<{
      success: boolean;
      message: string;
      subscriptions_notified: number;
    }> => {
      return apiFetch('/push/test', {
        method: 'POST',
      });
    },

    /**
     * Get notification preferences for a subscription (Story P4-1.4)
     * @param endpoint Push subscription endpoint
     * @returns Notification preferences
     */
    getPreferences: async (endpoint: string): Promise<{
      id: string;
      subscription_id: string;
      enabled_cameras: string[] | null;
      enabled_object_types: string[] | null;
      quiet_hours_enabled: boolean;
      quiet_hours_start: string | null;
      quiet_hours_end: string | null;
      timezone: string;
      sound_enabled: boolean;
      created_at: string | null;
      updated_at: string | null;
    }> => {
      return apiFetch('/push/preferences', {
        method: 'POST',
        body: JSON.stringify({ endpoint }),
      });
    },

    /**
     * Update notification preferences for a subscription (Story P4-1.4)
     * @param request Preference update request
     * @returns Updated preferences
     */
    updatePreferences: async (request: {
      endpoint: string;
      enabled_cameras?: string[] | null;
      enabled_object_types?: string[] | null;
      quiet_hours_enabled: boolean;
      quiet_hours_start?: string | null;
      quiet_hours_end?: string | null;
      timezone: string;
      sound_enabled: boolean;
    }): Promise<{
      id: string;
      subscription_id: string;
      enabled_cameras: string[] | null;
      enabled_object_types: string[] | null;
      quiet_hours_enabled: boolean;
      quiet_hours_start: string | null;
      quiet_hours_end: string | null;
      timezone: string;
      sound_enabled: boolean;
      created_at: string | null;
      updated_at: string | null;
    }> => {
      return apiFetch('/push/preferences', {
        method: 'PUT',
        body: JSON.stringify(request),
      });
    },

    // ============================================================================
    // Device Management (Story P12-2.3)
    // ============================================================================

    /**
     * List all registered devices for the current user
     * @returns List of devices with total count
     */
    listDevices: async (): Promise<{
      devices: Array<{
        id: string;
        user_id: string;
        device_id: string;
        platform: 'ios' | 'android' | 'web';
        name: string | null;
        device_model: string | null;
        pairing_confirmed: boolean;
        inactive_warning: boolean;
        last_seen_at: string | null;
        created_at: string;
        updated_at: string | null;
      }>;
      total: number;
    }> => {
      return apiFetch('/devices');
    },

    /**
     * Update a device (rename)
     * @param id Device UUID
     * @param data Update data
     * @returns Updated device
     */
    updateDevice: async (id: string, data: { name?: string; push_token?: string }): Promise<{
      id: string;
      device_id: string;
      platform: string;
      name: string | null;
      device_model: string | null;
      pairing_confirmed: boolean;
      inactive_warning: boolean;
      last_seen_at: string | null;
      created_at: string;
    }> => {
      return apiFetch(`/devices/${encodeURIComponent(id)}`, {
        method: 'PUT',
        body: JSON.stringify(data),
      });
    },

    /**
     * Revoke (delete) a device registration
     * @param deviceId The device_id (not UUID) to revoke
     */
    revokeDevice: async (deviceId: string): Promise<void> => {
      await apiFetch(`/devices/${encodeURIComponent(deviceId)}`, {
        method: 'DELETE',
      });
    },

    /**
     * Remove all inactive devices (90+ days)
     * @returns Count of removed devices
     */
    cleanupInactiveDevices: async (): Promise<{ removed_count: number }> => {
      return apiFetch('/devices/inactive', {
        method: 'DELETE',
      });
    },
  },

  // ============================================================================
  // Activity Summaries (Story P4-4.4, P4-4.5)
  // ============================================================================
  summaries: {
    /**
     * Get recent summaries (today and yesterday)
     * @returns Recent summaries for dashboard display
     */
    recent: async (): Promise<RecentSummariesResponse> => {
      return apiFetch('/summaries/recent');
    },

    /**
     * Generate an on-demand summary
     * @param params Generation parameters
     * @returns Generated summary
     */
    generate: async (params: SummaryGenerateRequest): Promise<SummaryGenerateResponse> => {
      return apiFetch('/summaries/generate', {
        method: 'POST',
        body: JSON.stringify(params),
      });
    },

    /**
     * List summaries with pagination
     * @param limit Max summaries to return
     * @param offset Pagination offset
     * @returns Summary list
     */
    list: async (limit = 20, offset = 0): Promise<SummaryListResponse> => {
      return apiFetch(`/summaries?limit=${limit}&offset=${offset}`);
    },

    /**
     * Get feedback for a summary (Story P9-3.4)
     * @param summaryId Summary UUID
     * @returns Summary feedback or throws 404 if not found
     */
    getFeedback: async (summaryId: string): Promise<SummaryFeedbackResponse> => {
      return apiFetch(`/summaries/${summaryId}/feedback`);
    },

    /**
     * Submit feedback for a summary (Story P9-3.4)
     * @param summaryId Summary UUID
     * @param feedback Rating and optional correction text
     * @returns Created feedback
     */
    submitFeedback: async (
      summaryId: string,
      feedback: { rating: 'positive' | 'negative'; correction_text?: string | null }
    ): Promise<SummaryFeedbackResponse> => {
      return apiFetch(`/summaries/${summaryId}/feedback`, {
        method: 'POST',
        body: JSON.stringify(feedback),
      });
    },

    /**
     * Update feedback for a summary (Story P9-3.4)
     * @param summaryId Summary UUID
     * @param feedback Updated rating and/or correction text
     * @returns Updated feedback
     */
    updateFeedback: async (
      summaryId: string,
      feedback: { rating?: 'positive' | 'negative'; correction_text?: string | null }
    ): Promise<SummaryFeedbackResponse> => {
      return apiFetch(`/summaries/${summaryId}/feedback`, {
        method: 'PUT',
        body: JSON.stringify(feedback),
      });
    },

    /**
     * Delete feedback for a summary (Story P9-3.4)
     * @param summaryId Summary UUID
     */
    deleteFeedback: async (summaryId: string): Promise<void> => {
      await apiFetch(`/summaries/${summaryId}/feedback`, {
        method: 'DELETE',
      });
    },
  },

  // ============================================================================
  // AI Service (Story P8-3.3)
  // ============================================================================
  ai: {
    /**
     * Refine the AI description prompt using feedback data (Story P8-3.3)
     * @param request Current prompt and options
     * @returns Suggested refined prompt with analysis stats
     */
    refinePrompt: async (request: PromptRefinementRequest): Promise<PromptRefinementResponse> => {
      return apiFetch('/ai/refine-prompt', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },
  },

  // ============================================================================
  // Cloudflare Tunnel (Story P11-1.3)
  // ============================================================================
  // ============================================================================
  // API Keys (Story P13-1.6)
  // ============================================================================
  apiKeys: {
    /**
     * List all API keys
     * @param includeRevoked Whether to include revoked keys
     * @returns List of API keys
     */
    list: async (includeRevoked = false): Promise<IAPIKeyListItem[]> => {
      const params = includeRevoked ? '?include_revoked=true' : '';
      return apiFetch(`/api-keys${params}`);
    },

    /**
     * Create a new API key
     * @param request Key creation parameters
     * @returns Created key with full key value (only shown once)
     */
    create: async (request: IAPIKeyCreateRequest): Promise<IAPIKeyCreateResponse> => {
      return apiFetch('/api-keys/', {
        method: 'POST',
        body: JSON.stringify(request),
      });
    },

    /**
     * Get a specific API key by ID
     * @param keyId API key UUID
     * @returns API key details
     */
    get: async (keyId: string): Promise<IAPIKeyListItem> => {
      return apiFetch(`/api-keys/${keyId}`);
    },

    /**
     * Revoke an API key
     * @param keyId API key UUID
     * @returns Confirmation message
     */
    revoke: async (keyId: string): Promise<{ message: string }> => {
      return apiFetch(`/api-keys/${keyId}`, {
        method: 'DELETE',
      });
    },

    /**
     * Get API key usage statistics
     * @param keyId API key UUID
     * @returns Usage statistics
     */
    getUsage: async (keyId: string): Promise<IAPIKeyUsage> => {
      return apiFetch(`/api-keys/${keyId}/usage`);
    },
  },

  tunnel: {
    /**
     * Get Cloudflare Tunnel status
     * @returns Current tunnel status
     */
    getStatus: async (): Promise<TunnelStatus> => {
      return apiFetch('/system/tunnel/status');
    },

    /**
     * Start Cloudflare Tunnel
     * @param token Optional tunnel token (uses stored if not provided)
     * @returns Action result with updated status
     */
    start: async (token?: string): Promise<TunnelActionResponse> => {
      return apiFetch('/system/tunnel/start', {
        method: 'POST',
        body: token ? JSON.stringify({ token }) : undefined,
      });
    },

    /**
     * Stop Cloudflare Tunnel
     * @returns Action result with updated status
     */
    stop: async (): Promise<TunnelActionResponse> => {
      return apiFetch('/system/tunnel/stop', {
        method: 'POST',
      });
    },

    /**
     * Test Cloudflare Tunnel connectivity (Story P13-2.4)
     * Tests connection without persisting configuration
     * @param token Tunnel token to test
     * @returns Test result with latency and hostname
     */
    test: async (token: string): Promise<TunnelTestResponse> => {
      return apiFetch('/system/tunnel/test', {
        method: 'POST',
        body: JSON.stringify({ token }),
      });
    },
  },
};

// ============================================================================
// AI Prompt Refinement Types (Story P8-3.3)
// ============================================================================

export interface PromptRefinementRequest {
  current_prompt: string;
  include_feedback?: boolean;
  max_feedback_samples?: number;
}

export interface PromptRefinementResponse {
  suggested_prompt: string;
  changes_summary: string;
  feedback_analyzed: number;
  positive_examples: number;
  negative_examples: number;
  provider_used: string; // Story P9-1.6: AI provider name for display
}

// ============================================================================
// Exported Types for Activity Summaries (Story P4-4.4, P4-4.5)
// ============================================================================

export interface RecentSummaryItem {
  id: string;
  date: string;
  period: 'morning' | 'afternoon' | 'evening' | 'night' | 'daily';
  event_count: number;
  summary_text: string;
  highlights: string[];
  created_at: string;
  // Stats for display
  camera_count: number;
  alert_count: number;
  doorbell_count: number;
  person_count: number;
  vehicle_count: number;
}

export interface RecentSummariesResponse {
  summaries: RecentSummaryItem[];
  today: RecentSummaryItem | null;
  yesterday: RecentSummaryItem | null;
}

export interface SummaryGenerateRequest {
  hours_back?: number;
  start_time?: string;
  end_time?: string;
  camera_ids?: number[];
}

export interface SummaryGenerateResponse {
  id: string;
  summary_text: string;
  event_count: number;
  period_start: string;
  period_end: string;
  highlights: string[];
  created_at: string;
  provider_used?: string;
  // Stats for display
  camera_count: number;
  alert_count: number;
  doorbell_count: number;
  person_count: number;
  vehicle_count: number;
}

export interface SummaryStats {
  total_summaries: number;
  avg_events_per_summary: number;
}

export interface SummaryListResponse {
  summaries: RecentSummaryItem[];
  total: number;
  stats: SummaryStats;
}

// Story P9-3.4: Summary Feedback
export interface SummaryFeedbackResponse {
  id: string;
  summary_id: string;
  rating: 'positive' | 'negative';
  correction_text: string | null;
  created_at: string;
  updated_at: string | null;
}

// ============================================================================
// Cloudflare Tunnel Types (Story P11-1.3)
// ============================================================================

export interface TunnelStatus {
  status: 'disconnected' | 'connecting' | 'connected' | 'error';
  is_connected: boolean;
  is_running: boolean;
  hostname: string | null;
  error: string | null;
  enabled: boolean;
  uptime_seconds: number;
  last_connected: string | null;
  reconnect_count: number;
}

export interface TunnelActionResponse {
  success: boolean;
  message: string;
  status?: TunnelStatus;
}

// Story P13-2.4: Tunnel connectivity test response
export interface TunnelTestResponse {
  success: boolean;
  error: string | null;
  latency_ms: number | null;
  hostname: string | null;
}

// Epic P13-3: Entity Reprocessing types
export interface ReprocessingFilters {
  start_date?: string;
  end_date?: string;
  camera_id?: string;
  only_unmatched?: boolean;
}

export interface ReprocessingEstimate {
  estimated_events: number;
  filters: ReprocessingFilters;
}

export interface ReprocessingJob {
  job_id: string;
  status: 'pending' | 'running' | 'completed' | 'cancelled' | 'failed';
  total_events: number;
  processed: number;
  matched: number;
  embeddings_generated: number;
  errors: number;
  percent_complete: number;
  started_at: string | null;
  completed_at: string | null;
  error_message: string | null;
  filters: ReprocessingFilters;
}

// WebSocket message types for reprocessing (P13-3.3)
export interface ReprocessingProgressMessage {
  type: 'reprocessing_progress';
  data: {
    job_id: string;
    processed: number;
    total: number;
    matched: number;
    embeddings_generated: number;
    errors: number;
    percent_complete: number;
  };
  timestamp: string;
}

export interface ReprocessingCompleteMessage {
  type: 'reprocessing_complete';
  data: {
    job_id: string;
    status: string;
    total_processed: number;
    total_matched: number;
    embeddings_generated: number;
    total_errors: number;
    duration_seconds: number;
    error_message: string | null;
  };
  timestamp: string;
}
