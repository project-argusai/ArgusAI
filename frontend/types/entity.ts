/**
 * TypeScript types for Entity Management (Story P4-3.6)
 * Types for recognized entities (recurring visitors) from the Temporal Context Engine
 */

/**
 * Entity type enumeration
 */
export type EntityType = 'person' | 'vehicle' | 'unknown';

/**
 * Base entity response from API
 * Returned by GET /api/v1/context/entities
 * Note: entity_type is string from API but should be one of EntityType values
 */
export interface IEntity {
  id: string;
  entity_type: string; // 'person' | 'vehicle' | 'unknown' from API
  name: string | null;
  thumbnail_path: string | null;
  /** Reference-gallery crop used when the event thumbnail is missing or fails to load. */
  gallery_thumbnail_url?: string | null;
  first_seen_at: string;
  last_seen_at: string;
  occurrence_count: number;
  /** Stored vehicle attributes. Present for vehicles; null or omitted otherwise. */
  vehicle_color?: string | null;
  vehicle_make?: string | null;
  vehicle_model?: string | null;
  vehicle_signature?: string | null;
}

/**
 * Event summary included in entity detail response
 */
export interface IEventSummaryForEntity {
  id: string;
  timestamp: string;
  description: string;
  thumbnail_url: string | null;
  camera_id: string;
  similarity_score: number;
}

/**
 * Detailed entity response with recent events
 * Returned by GET /api/v1/context/entities/{id}
 */
export interface IEntityDetail extends IEntity {
  notes: string | null;
  is_vip: boolean;
  is_blocked: boolean;
  created_at: string;
  updated_at: string;
  recent_events: IEventSummaryForEntity[];
}

/**
 * Response for entity list endpoint
 * Returned by GET /api/v1/context/entities
 */
export interface IEntityListResponse {
  entities: IEntity[];
  total: number;
}

/**
 * Request parameters for listing entities
 */
export interface IEntityQueryParams {
  limit?: number;
  offset?: number;
  entity_type?: EntityType;
  named_only?: boolean;
}

/**
 * Request body for updating an entity (Story P16-3.1)
 */
export interface IEntityUpdateRequest {
  name?: string | null;
  entity_type?: EntityType;
  is_vip?: boolean;
  is_blocked?: boolean;
  notes?: string | null;
}
