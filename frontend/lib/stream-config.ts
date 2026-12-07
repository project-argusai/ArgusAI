/**
 * Shared metadata, validation and payload helpers for the Protect stream
 * settings UI (#691 Phase 3 PR4).
 *
 * Bounds mirror backend/app/schemas/stream_config.py so the global Settings
 * card and the per-camera override editor validate exactly like the API.
 */

import type {
  CameraStreamConfig,
  EditableStreamField,
  StreamConfigSource,
  SystemStreamSettingKey,
  SystemStreamSettings,
} from '@/types/stream-config';

export const SAMPLE_FPS_MIN = 0.5;
export const SAMPLE_FPS_MAX = 2.0;
export const RING_SECONDS_MIN = 2;
export const RING_SECONDS_MAX = 30;
export const VLM_FRAMES_MIN = 1;
export const VLM_FRAMES_MAX = 8;
export const VLM_WINDOW_MIN = 0.5;
export const VLM_WINDOW_MAX = 10.0;
export const VLM_ANCHOR_OFFSET_MIN = 0;
export const VLM_ANCHOR_OFFSET_MAX = 5.0;

export interface StreamSelectOption {
  value: string;
  label: string;
}

interface BaseFieldMeta {
  field: EditableStreamField;
  systemKey: SystemStreamSettingKey;
  label: string;
  description: string;
}

export interface SelectFieldMeta extends BaseFieldMeta {
  kind: 'select';
  options: StreamSelectOption[];
}

export interface BooleanFieldMeta extends BaseFieldMeta {
  kind: 'boolean';
}

export interface NumberFieldMeta extends BaseFieldMeta {
  kind: 'number';
  min: number;
  max: number;
  step: number;
  integer: boolean;
  unit?: string;
}

export type StreamFieldMeta = SelectFieldMeta | BooleanFieldMeta | NumberFieldMeta;

export const STREAM_FIELDS: StreamFieldMeta[] = [
  {
    field: 'stream_channel',
    systemKey: 'protect_stream_channel',
    kind: 'select',
    label: 'Detector channel',
    description: 'Protect RTSPS channel read by the motion/detector loop.',
    options: [
      { value: 'low', label: 'Low' },
      { value: 'medium', label: 'Medium' },
      { value: 'high', label: 'High' },
    ],
  },
  {
    field: 'sample_fps',
    systemKey: 'protect_stream_sample_fps',
    kind: 'number',
    label: 'Sample rate',
    description: `Decoded frames per second (${SAMPLE_FPS_MIN}–${SAMPLE_FPS_MAX}).`,
    min: SAMPLE_FPS_MIN,
    max: SAMPLE_FPS_MAX,
    step: 0.1,
    integer: false,
    unit: 'fps',
  },
  {
    field: 'mode',
    systemKey: 'protect_stream_mode',
    kind: 'select',
    label: 'Detector mode',
    description:
      'Continuous applies only to the Low motion/detector loop. It never makes timer-driven VLM calls; AI analysis still runs only on detections.',
    options: [
      { value: 'motion_gated', label: 'Motion gated' },
      { value: 'continuous', label: 'Continuous (detector loop only)' },
    ],
  },
  {
    field: 'ring_enabled',
    systemKey: 'protect_ring_enabled',
    kind: 'boolean',
    label: 'Packet ring buffer',
    description: 'Keep a High-channel compressed packet ring for detection-time key frames.',
  },
  {
    field: 'ring_seconds',
    systemKey: 'protect_ring_seconds',
    kind: 'number',
    label: 'Ring depth',
    description: `Seconds of compressed video kept in the ring (${RING_SECONDS_MIN}–${RING_SECONDS_MAX}).`,
    min: RING_SECONDS_MIN,
    max: RING_SECONDS_MAX,
    step: 1,
    integer: true,
    unit: 's',
  },
  {
    field: 'vlm_frames',
    systemKey: 'vlm_frames',
    kind: 'number',
    label: 'Frames per VLM call',
    description: `Frames sent with each AI description (${VLM_FRAMES_MIN}–${VLM_FRAMES_MAX}).`,
    min: VLM_FRAMES_MIN,
    max: VLM_FRAMES_MAX,
    step: 1,
    integer: true,
  },
  {
    field: 'vlm_window_seconds',
    systemKey: 'vlm_window_seconds',
    kind: 'number',
    label: 'VLM frame window',
    description: `Window around the detection time the VLM frames come from (${VLM_WINDOW_MIN}–${VLM_WINDOW_MAX} s).`,
    min: VLM_WINDOW_MIN,
    max: VLM_WINDOW_MAX,
    step: 0.5,
    integer: false,
    unit: 's',
  },
  {
    field: 'vlm_anchor_offset_seconds',
    systemKey: 'vlm_anchor_offset_seconds',
    kind: 'number',
    label: 'VLM frame offset',
    description: `When Protect gives no detection peak, centre the frames this many seconds after the event start (${VLM_ANCHOR_OFFSET_MIN}–${VLM_ANCHOR_OFFSET_MAX} s; 0 = at the start).`,
    min: VLM_ANCHOR_OFFSET_MIN,
    max: VLM_ANCHOR_OFFSET_MAX,
    step: 0.5,
    integer: false,
    unit: 's',
  },
];

export const SYSTEM_STREAM_SETTING_KEYS: SystemStreamSettingKey[] = STREAM_FIELDS.map((m) => m.systemKey);

/**
 * Form draft value for one field. `null` = not overridden (inherit / use the
 * .env default). Otherwise the raw control value: the option value for
 * selects, `'true'`/`'false'` for booleans, and the typed text for numbers.
 */
export type StreamDraftValue = string | null;
export type StreamDraft = Record<EditableStreamField, StreamDraftValue>;

type StreamValue = string | number | boolean;

/** Convert a stored typed value to a draft value. */
export function toDraftValue(value: StreamValue | null | undefined): StreamDraftValue {
  if (value === null || value === undefined) return null;
  return String(value);
}

export interface ParsedDraftValue {
  value: StreamValue | null;
  error: string | null;
}

/** Parse and validate one draft value against the backend bounds. */
export function parseDraftValue(meta: StreamFieldMeta, raw: StreamDraftValue): ParsedDraftValue {
  if (raw === null) return { value: null, error: null };
  if (meta.kind === 'boolean') {
    if (raw === 'true') return { value: true, error: null };
    if (raw === 'false') return { value: false, error: null };
    return { value: null, error: 'Choose on or off' };
  }
  if (meta.kind === 'select') {
    if (meta.options.some((o) => o.value === raw)) return { value: raw, error: null };
    return { value: null, error: 'Choose a valid option' };
  }
  const text = raw.trim();
  const rangeMessage = `Enter ${meta.integer ? 'a whole number' : 'a value'} from ${meta.min} to ${meta.max}`;
  if (text === '' || !/^-?\d*(\.\d+)?$/.test(text)) {
    return { value: null, error: rangeMessage };
  }
  const num = Number(text);
  if (!Number.isFinite(num) || num < meta.min || num > meta.max) {
    return { value: null, error: rangeMessage };
  }
  if (meta.integer && !Number.isInteger(num)) {
    return { value: null, error: rangeMessage };
  }
  return { value: num, error: null };
}

/** Field → error message for every invalid draft value. */
export function validateDraft(draft: StreamDraft): Partial<Record<EditableStreamField, string>> {
  const errors: Partial<Record<EditableStreamField, string>> = {};
  for (const meta of STREAM_FIELDS) {
    const { error } = parseDraftValue(meta, draft[meta.field]);
    if (error) errors[meta.field] = error;
  }
  return errors;
}

/** Draft from the 8 system settings (null = not overridden). */
export function draftFromSystemSettings(settings: Partial<SystemStreamSettings> | null | undefined): StreamDraft {
  const draft = {} as StreamDraft;
  for (const meta of STREAM_FIELDS) {
    draft[meta.field] = toDraftValue(settings?.[meta.systemKey] ?? null);
  }
  return draft;
}

/** Draft from a stored per-camera override (null = inherit). */
export function draftFromCameraConfig(config: CameraStreamConfig | null | undefined): StreamDraft {
  const draft = {} as StreamDraft;
  for (const meta of STREAM_FIELDS) {
    draft[meta.field] = toDraftValue(config?.[meta.field] ?? null);
  }
  return draft;
}

/**
 * Minimal PUT /system/settings body for the 8 stream overrides.
 *
 * Only fields whose value changed are included. A field changed back to "use
 * the .env default" is sent as an explicit `null` (the backend deletes the
 * stored override); untouched fields are omitted so they stay as they are.
 */
export function buildSystemStreamPayload(
  initial: Partial<SystemStreamSettings> | null | undefined,
  draft: StreamDraft
): Partial<SystemStreamSettings> {
  const payload: Record<string, StreamValue | null> = {};
  for (const meta of STREAM_FIELDS) {
    const parsed = parseDraftValue(meta, draft[meta.field]);
    if (parsed.error) continue; // never turn an invalid entry into a clear
    const before = initial?.[meta.systemKey] ?? null;
    if (before !== parsed.value) payload[meta.systemKey] = parsed.value;
  }
  return payload as Partial<SystemStreamSettings>;
}

/**
 * Per-camera override to store, or `null` to inherit everything.
 *
 * The backend replaces the stored override, so the body carries every field
 * that should stay overridden. Stored keys this card does not manage
 * (`trigger_source`, and any field a newer backend or the API added) are
 * preserved as-is so a save never silently wipes them. Null/undefined values
 * are dropped (null means inherit).
 */
export function buildCameraStreamConfigPayload(
  draft: StreamDraft,
  existing?: CameraStreamConfig | null
): CameraStreamConfig | null {
  const config: Record<string, StreamValue> = {};
  for (const meta of STREAM_FIELDS) {
    const parsed = parseDraftValue(meta, draft[meta.field]);
    if (parsed.error) {
      // Keep the stored value rather than silently dropping an override.
      const stored = existing?.[meta.field];
      if (stored !== null && stored !== undefined) config[meta.field] = stored;
      continue;
    }
    if (parsed.value !== null) config[meta.field] = parsed.value;
  }
  if (existing) {
    const managed = new Set<string>(STREAM_FIELDS.map((meta) => meta.field));
    for (const [key, value] of Object.entries(existing)) {
      if (managed.has(key) || value === null || value === undefined) continue;
      config[key] = value as StreamValue;
    }
  }
  return Object.keys(config).length > 0 ? (config as CameraStreamConfig) : null;
}

/** Whether two drafts hold the same effective values. */
export function draftsEqual(a: StreamDraft, b: StreamDraft): boolean {
  return STREAM_FIELDS.every((meta) => {
    const pa = parseDraftValue(meta, a[meta.field]);
    const pb = parseDraftValue(meta, b[meta.field]);
    if (pa.error || pb.error) return a[meta.field] === b[meta.field];
    return pa.value === pb.value;
  });
}

/** Human-readable value for display. */
export function formatStreamValue(meta: StreamFieldMeta, value: StreamValue | null | undefined): string {
  if (value === null || value === undefined) return '—';
  if (meta.kind === 'boolean') return value ? 'On' : 'Off';
  if (meta.kind === 'select') return meta.options.find((o) => o.value === value)?.label ?? String(value);
  return meta.unit ? `${value} ${meta.unit}` : String(value);
}

export function describeSource(source: StreamConfigSource | undefined): string {
  switch (source) {
    case 'camera':
      return 'Overridden';
    case 'system':
      return 'Inherited (system setting)';
    default:
      return 'Inherited (.env default)';
  }
}

/** Format a byte count with binary units (e.g. 12.5 MB). */
export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const digits = unit === 0 || value >= 100 ? 0 : 1;
  return `${value.toFixed(digits)} ${units[unit]}`;
}

const ERROR_CODE_PATTERN = /^[A-Za-z0-9_.:-]{1,64}$/;

/**
 * Defense in depth for `last_error`: the backend only returns short fixed
 * codes (e.g. `timeout`, `error:TimeoutError`). Anything that does not look
 * like a code (a URL, an address, free text) is never rendered.
 */
export function sanitizeStreamErrorCode(code: string | null | undefined): string | null {
  if (!code) return null;
  const trimmed = code.trim();
  if (!ERROR_CODE_PATTERN.test(trimmed) || trimmed.includes('//') || /\d+\.\d+\.\d+\.\d+/.test(trimmed)) {
    return 'unknown_error';
  }
  return trimmed;
}
