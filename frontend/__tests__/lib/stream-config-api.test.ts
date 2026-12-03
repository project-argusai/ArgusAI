/**
 * API client wiring for the Protect stream config endpoints (#691 Phase 3 PR4).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

import { apiClient } from '@/lib/api-client';

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('stream config API client', () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('GETs camera stream status', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ camera_id: 'cam-1', active: false }));
    const status = await apiClient.cameras.getStreamStatus('cam-1');
    expect(status.camera_id).toBe('cam-1');
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/v1/cameras/cam-1/stream-status');
    expect(init.method ?? 'GET').toBe('GET');
    expect(init.credentials).toBe('include');
  });

  it('GETs a Protect camera stream config and unwraps data', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ data: { camera_id: 'cam-1', stream_config: null }, meta: {} }));
    const data = await apiClient.protect.getCameraStreamConfig('ctrl-1', 'pcam/1');
    expect(data.camera_id).toBe('cam-1');
    expect(fetchMock.mock.calls[0][0]).toBe('/api/v1/protect/controllers/ctrl-1/cameras/pcam%2F1/stream-config');
  });

  it('PUTs a partial override or explicit null', async () => {
    fetchMock.mockImplementation(async () => jsonResponse({ data: { camera_id: 'cam-1' }, meta: {} }));

    await apiClient.protect.updateCameraStreamConfig('ctrl-1', 'pcam-1', { vlm_frames: 4 });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/v1/protect/controllers/ctrl-1/cameras/pcam-1/stream-config');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body)).toEqual({ stream_config: { vlm_frames: 4 } });

    await apiClient.protect.updateCameraStreamConfig('ctrl-1', 'pcam-1', null);
    const [, clearInit] = fetchMock.mock.calls[1];
    expect(JSON.parse(clearInit.body)).toEqual({ stream_config: null });
  });

  it('keeps explicit nulls in PUT /system/settings', async () => {
    fetchMock.mockResolvedValue(jsonResponse({}));
    await apiClient.settings.update({ protect_stream_sample_fps: null, vlm_frames: 4 });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/v1/system/settings');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body)).toEqual({ protect_stream_sample_fps: null, vlm_frames: 4 });
  });
});
