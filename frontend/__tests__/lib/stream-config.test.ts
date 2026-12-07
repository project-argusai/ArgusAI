/**
 * Protect stream config helpers (#691 Phase 3 PR4).
 */
import { describe, it, expect } from 'vitest';

import {
  STREAM_FIELDS,
  buildCameraStreamConfigPayload,
  buildSystemStreamPayload,
  draftFromCameraConfig,
  draftFromSystemSettings,
  draftsEqual,
  formatBytes,
  parseDraftValue,
  sanitizeStreamErrorCode,
  validateDraft,
  type StreamDraft,
} from '@/lib/stream-config';

const meta = (field: string) => {
  const m = STREAM_FIELDS.find((f) => f.field === field);
  if (!m) throw new Error(`missing ${field}`);
  return m;
};

const emptyDraft = (): StreamDraft => draftFromCameraConfig(null);

describe('stream field metadata', () => {
  it('covers the 8 runtime-overridable fields with backend bounds', () => {
    expect(STREAM_FIELDS.map((m) => m.systemKey)).toEqual([
      'protect_stream_channel',
      'protect_stream_sample_fps',
      'protect_stream_mode',
      'protect_ring_enabled',
      'protect_ring_seconds',
      'vlm_frames',
      'vlm_window_seconds',
      'vlm_anchor_offset_seconds',
    ]);
    expect(meta('sample_fps')).toMatchObject({ min: 0.5, max: 2.0, integer: false });
    expect(meta('ring_seconds')).toMatchObject({ min: 2, max: 30, integer: true });
    expect(meta('vlm_frames')).toMatchObject({ min: 1, max: 8, integer: true });
    expect(meta('vlm_window_seconds')).toMatchObject({ min: 0.5, max: 10, integer: false });
    expect(meta('vlm_anchor_offset_seconds')).toMatchObject({ min: 0, max: 5, integer: false });
  });

  it('notes continuous mode is detector-loop only', () => {
    expect(meta('mode').description).toMatch(/Low motion\/detector loop/);
    expect(meta('mode').description).toMatch(/never makes timer-driven VLM calls/);
  });
});

describe('parseDraftValue', () => {
  it('treats null as not overridden', () => {
    expect(parseDraftValue(meta('sample_fps'), null)).toEqual({ value: null, error: null });
  });

  it.each([
    ['sample_fps', '0.5', 0.5],
    ['sample_fps', '2', 2],
    ['ring_seconds', '2', 2],
    ['ring_seconds', '30', 30],
    ['vlm_frames', '1', 1],
    ['vlm_frames', '8', 8],
    ['vlm_window_seconds', '0.5', 0.5],
    ['vlm_window_seconds', '10', 10],
    ['vlm_anchor_offset_seconds', '0', 0],
    ['vlm_anchor_offset_seconds', '1.5', 1.5],
    ['vlm_anchor_offset_seconds', '5', 5],
  ])('accepts %s=%s at the bounds', (field, raw, expected) => {
    expect(parseDraftValue(meta(field), raw)).toEqual({ value: expected, error: null });
  });

  it.each([
    ['sample_fps', '0.4'],
    ['sample_fps', '2.1'],
    ['ring_seconds', '1'],
    ['ring_seconds', '31'],
    ['ring_seconds', '10.5'],
    ['vlm_frames', '0'],
    ['vlm_frames', '9'],
    ['vlm_frames', '2.5'],
    ['vlm_window_seconds', '0.4'],
    ['vlm_window_seconds', '10.5'],
    ['vlm_anchor_offset_seconds', '-0.5'],
    ['vlm_anchor_offset_seconds', '5.5'],
    ['sample_fps', 'abc'],
    ['sample_fps', '1e1'],
    ['sample_fps', ' '],
  ])('rejects %s=%s', (field, raw) => {
    const parsed = parseDraftValue(meta(field), raw);
    expect(parsed.value).toBeNull();
    expect(parsed.error).toMatch(/from/);
  });

  it('validates select and boolean values', () => {
    expect(parseDraftValue(meta('stream_channel'), 'medium').value).toBe('medium');
    expect(parseDraftValue(meta('stream_channel'), 'ultra').error).toBeTruthy();
    expect(parseDraftValue(meta('mode'), 'continuous').value).toBe('continuous');
    expect(parseDraftValue(meta('ring_enabled'), 'false').value).toBe(false);
    expect(parseDraftValue(meta('ring_enabled'), 'yes').error).toBeTruthy();
  });
});

describe('buildSystemStreamPayload', () => {
  const initial = {
    protect_stream_channel: 'medium' as const,
    protect_stream_sample_fps: 1.5,
    protect_stream_mode: null,
    protect_ring_enabled: true,
    protect_ring_seconds: null,
    vlm_frames: 4,
    vlm_window_seconds: null,
    vlm_anchor_offset_seconds: null,
  };

  it('is empty when nothing changed', () => {
    expect(buildSystemStreamPayload(initial, draftFromSystemSettings(initial))).toEqual({});
  });

  it('sends only changed fields and an explicit null to clear an override', () => {
    const draft = draftFromSystemSettings(initial);
    draft.sample_fps = null; // reset to .env default
    draft.ring_seconds = '12'; // new override
    draft.vlm_frames = '4.0'; // same number, not a change
    expect(buildSystemStreamPayload(initial, draft)).toEqual({
      protect_stream_sample_fps: null,
      protect_ring_seconds: 12,
    });
  });

  it('never turns an invalid entry into a clear', () => {
    const draft = draftFromSystemSettings(initial);
    draft.vlm_frames = '99';
    expect(buildSystemStreamPayload(initial, draft)).toEqual({});
  });

  it('clears every override when all fields reset', () => {
    const payload = buildSystemStreamPayload(initial, emptyDraft());
    expect(payload).toEqual({
      protect_stream_channel: null,
      protect_stream_sample_fps: null,
      protect_ring_enabled: null,
      vlm_frames: null,
    });
  });
});

describe('buildCameraStreamConfigPayload', () => {
  it('returns null when nothing is overridden', () => {
    expect(buildCameraStreamConfigPayload(emptyDraft())).toBeNull();
  });

  it('returns a partial override with typed values', () => {
    const draft = emptyDraft();
    draft.vlm_frames = '4';
    draft.ring_enabled = 'true';
    draft.stream_channel = 'high';
    expect(buildCameraStreamConfigPayload(draft)).toEqual({
      vlm_frames: 4,
      ring_enabled: true,
      stream_channel: 'high',
    });
  });

  it('preserves a stored trigger_source and keeps stored values for invalid edits', () => {
    const existing = { trigger_source: 'protect_smart_detect' as const, ring_seconds: 10 };
    const draft = draftFromCameraConfig(existing);
    draft.ring_seconds = '99';
    expect(buildCameraStreamConfigPayload(draft, existing)).toEqual({
      ring_seconds: 10,
      trigger_source: 'protect_smart_detect',
    });
  });
});

describe('buildCameraStreamConfigPayload key preservation (M1)', () => {
  it('keeps a stored vlm_anchor_offset_seconds while another field is edited', () => {
    const existing = { ring_enabled: true, vlm_anchor_offset_seconds: 3 };
    const draft = draftFromCameraConfig(existing);
    draft.vlm_frames = '4';
    expect(buildCameraStreamConfigPayload(draft, existing)).toEqual({
      ring_enabled: true,
      vlm_frames: 4,
      vlm_anchor_offset_seconds: 3,
    });
  });

  it('preserves unknown keys from the stored config', () => {
    const existing = { ring_enabled: true, future_field: 7, other_flag: false } as never;
    const payload = buildCameraStreamConfigPayload(draftFromCameraConfig(existing), existing);
    expect(payload).toEqual({ ring_enabled: true, future_field: 7, other_flag: false });
  });

  it('does not carry over null or undefined stored values', () => {
    const existing = { vlm_frames: 2, future_field: null } as never;
    const payload = buildCameraStreamConfigPayload(draftFromCameraConfig(existing), existing);
    expect(payload).toEqual({ vlm_frames: 2 });
  });

  it('lets an edited managed field win and a cleared managed field drop out', () => {
    const existing = { vlm_frames: 2, vlm_anchor_offset_seconds: 1 };
    const draft = draftFromCameraConfig(existing);
    draft.vlm_frames = null; // back to inherit
    draft.vlm_anchor_offset_seconds = '2.5';
    expect(buildCameraStreamConfigPayload(draft, existing)).toEqual({ vlm_anchor_offset_seconds: 2.5 });
  });

  it('returns null when only cleared fields remain and nothing else is stored', () => {
    const existing = { vlm_anchor_offset_seconds: 3 };
    const draft = draftFromCameraConfig(existing);
    draft.vlm_anchor_offset_seconds = null;
    expect(buildCameraStreamConfigPayload(draft, existing)).toBeNull();
  });
});

describe('validateDraft / draftsEqual', () => {
  it('reports per-field errors', () => {
    const draft = emptyDraft();
    draft.sample_fps = '5';
    draft.vlm_frames = '3';
    expect(Object.keys(validateDraft(draft))).toEqual(['sample_fps']);
  });

  it('compares numerically', () => {
    const a = emptyDraft();
    const b = emptyDraft();
    a.sample_fps = '1';
    b.sample_fps = '1.0';
    expect(draftsEqual(a, b)).toBe(true);
    b.sample_fps = '1.5';
    expect(draftsEqual(a, b)).toBe(false);
  });
});

describe('formatBytes', () => {
  it.each([
    [0, '0 B'],
    [512, '512 B'],
    [1536, '1.5 KB'],
    [12_582_912, '12.0 MB'],
    [50_331_648, '48.0 MB'],
    [157_286_400, '150 MB'],
  ])('formats %d as %s', (bytes, expected) => {
    expect(formatBytes(bytes)).toBe(expected);
  });
});

describe('sanitizeStreamErrorCode', () => {
  it('passes short codes through', () => {
    expect(sanitizeStreamErrorCode('timeout')).toBe('timeout');
    expect(sanitizeStreamErrorCode('error:TimeoutError')).toBe('error:TimeoutError');
    expect(sanitizeStreamErrorCode(null)).toBeNull();
  });

  it('never renders URLs, addresses, or free text', () => {
    expect(sanitizeStreamErrorCode('rtsps://camera.example.invalid:7441/redacted')).toBe('unknown_error');
    expect(sanitizeStreamErrorCode('192.0.2.10')).toBe('unknown_error');
    expect(sanitizeStreamErrorCode('connection refused by host')).toBe('unknown_error');
  });
});
