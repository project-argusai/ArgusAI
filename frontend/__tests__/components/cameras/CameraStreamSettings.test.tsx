/**
 * CameraStreamSettings / StreamStatusPanel (#691 Phase 3 PR4):
 * live stream status and per-camera stream_config overrides.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

import { CameraStreamSettings } from '@/components/cameras/CameraStreamSettings';
import { StreamStatusPanel } from '@/components/cameras/StreamStatusPanel';
import { apiClient } from '@/lib/api-client';
import { mockCamera } from '../../test-utils';
import type { CameraStreamStatus, ResolvedStreamConfig } from '@/types/stream-config';

const authState = { isAdmin: true };

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => authState,
}));

vi.mock('@/lib/api-client', () => ({
  apiClient: {
    cameras: {
      getStreamStatus: vi.fn(),
      update: vi.fn(),
    },
    protect: {
      updateCameraStreamConfig: vi.fn(),
    },
  },
}));

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}));

const resolved = (overrides: Partial<ResolvedStreamConfig> = {}): ResolvedStreamConfig => ({
  enabled: false,
  stream_channel: 'low',
  sample_fps: 1.0,
  mode: 'motion_gated',
  ring_enabled: false,
  ring_seconds: 10,
  vlm_frames: 1,
  vlm_window_seconds: 3.0,
  vlm_anchor_offset_seconds: 1.5,
  trigger_source: 'protect_smart_detect',
  frame_max_side: 1280,
  sources: {
    stream_channel: 'env',
    sample_fps: 'env',
    mode: 'env',
    ring_enabled: 'env',
    ring_seconds: 'env',
    vlm_frames: 'env',
    vlm_window_seconds: 'env',
    vlm_anchor_offset_seconds: 'env',
    trigger_source: 'env',
  },
  inherited: true,
  ...overrides,
});

const inactiveStatus = (config: ResolvedStreamConfig = resolved()): CameraStreamStatus => ({
  camera_id: 'cam-1',
  active: false,
  connected: false,
  channel: null,
  measured_fps: 0,
  ring_depth_seconds: 0,
  reconnect_count: 0,
  last_error: null,
  ring_active: false,
  ring_channel: null,
  ring_bytes: 0,
  effective_config: config,
});

const activeStatus: CameraStreamStatus = {
  camera_id: 'cam-1',
  active: true,
  connected: true,
  channel: 'low',
  measured_fps: 14.96,
  ring_depth_seconds: 9.5,
  reconnect_count: 2,
  last_error: 'timeout',
  ring_active: true,
  ring_channel: 'high',
  ring_bytes: 12_582_912,
  effective_config: resolved({ enabled: true, ring_enabled: true }),
};

const protectCamera = (overrides = {}) =>
  mockCamera({
    id: 'cam-1',
    name: 'Test Camera',
    source_type: 'protect',
    protect_controller_id: 'ctrl-1',
    protect_camera_id: 'pcam-1',
    stream_config: null,
    ...overrides,
  });

function renderWithClient(ui: React.ReactElement) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0, staleTime: 0 }, mutations: { retry: false } },
  });
  const user = userEvent.setup();
  render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
  return { user };
}

describe('StreamStatusPanel', () => {
  it('shows a quiet disabled state when PROTECT_STREAM_ENABLED is off', () => {
    render(<StreamStatusPanel status={inactiveStatus()} />);
    expect(screen.getByTestId('stream-status-disabled')).toBeInTheDocument();
    expect(screen.getByText('Protect streaming is off')).toBeInTheDocument();
    expect(screen.getByText('Disabled')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByTestId('stream-status-last-error')).not.toBeInTheDocument();
  });

  it('shows an inactive state when enabled but no reader runs', () => {
    render(<StreamStatusPanel status={inactiveStatus(resolved({ enabled: true }))} />);
    expect(screen.getByTestId('stream-status-inactive')).toBeInTheDocument();
    expect(screen.getByText('Inactive')).toBeInTheDocument();
  });

  it('shows connected state, channel, fps, ring depth, formatted ring bytes, reconnects and last error', () => {
    render(<StreamStatusPanel status={activeStatus} />);
    expect(screen.getByTestId('stream-status-active')).toBeInTheDocument();
    expect(screen.getByText('Connected')).toBeInTheDocument();
    expect(screen.getByTestId('stream-status-channel')).toHaveTextContent('Low');
    expect(screen.getByTestId('stream-status-fps')).toHaveTextContent('15.0 fps');
    expect(screen.getByTestId('stream-status-ring')).toHaveTextContent('Active (High)');
    expect(screen.getByTestId('stream-status-ring-depth')).toHaveTextContent('9.5 s');
    expect(screen.getByTestId('stream-status-ring-bytes')).toHaveTextContent('12.0 MB');
    expect(screen.getByTestId('stream-status-reconnects')).toHaveTextContent('2');
    expect(screen.getByTestId('stream-status-last-error')).toHaveTextContent('timeout');
  });

  it('shows reconnecting state and hides ring details when the ring is off', () => {
    render(
      <StreamStatusPanel
        status={{ ...activeStatus, connected: false, ring_active: false, ring_bytes: 0, last_error: 'error:TimeoutError' }}
      />
    );
    expect(screen.getByText('Reconnecting')).toBeInTheDocument();
    expect(screen.getByTestId('stream-status-ring')).toHaveTextContent('Off');
    expect(screen.queryByTestId('stream-status-ring-bytes')).not.toBeInTheDocument();
    expect(screen.getByTestId('stream-status-last-error')).toHaveTextContent('error:TimeoutError');
  });

  it('never renders a URL or address from last_error', () => {
    render(
      <StreamStatusPanel status={{ ...activeStatus, last_error: 'rtsps://camera.example.invalid:7441/redacted' }} />
    );
    expect(screen.getByTestId('stream-status-last-error')).toHaveTextContent('unknown_error');
    expect(screen.queryByText(/rtsps:|example\.invalid|redacted/)).not.toBeInTheDocument();
  });
});

describe('CameraStreamSettings', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    authState.isAdmin = true;
    vi.mocked(apiClient.cameras.getStreamStatus).mockResolvedValue(inactiveStatus());
  });

  it('shows inherited indicators and effective values from resolved sources', async () => {
    vi.mocked(apiClient.cameras.getStreamStatus).mockResolvedValue(
      inactiveStatus(
        resolved({
          vlm_frames: 4,
          sample_fps: 1.5,
          inherited: false,
          sources: {
            stream_channel: 'env',
            sample_fps: 'system',
            mode: 'env',
            ring_enabled: 'env',
            ring_seconds: 'env',
            vlm_frames: 'camera',
            vlm_window_seconds: 'env',
            vlm_anchor_offset_seconds: 'env',
          },
        })
      )
    );
    renderWithClient(<CameraStreamSettings camera={protectCamera({ stream_config: { vlm_frames: 4 } })} />);

    expect(await screen.findByTestId('stream-status-disabled')).toBeInTheDocument();
    expect(screen.getByTestId('stream-config-inherited')).toHaveTextContent('Has overrides');

    expect(screen.getByTestId('camera-stream-vlm_frames-state')).toHaveTextContent('Overridden');
    expect(screen.getByTestId('camera-stream-vlm_frames-effective')).toHaveTextContent('Effective: 4 · Overridden');
    expect(screen.getByTestId('camera-stream-sample_fps-state')).toHaveTextContent('Inherited');
    expect(screen.getByTestId('camera-stream-sample_fps-effective')).toHaveTextContent(
      'Effective: 1.5 fps · Inherited (system setting)'
    );
    expect(screen.getByTestId('camera-stream-ring_enabled-effective')).toHaveTextContent(
      'Effective: Off · Inherited (.env default)'
    );
    expect(screen.getByText('Changes apply without restarting capture.')).toBeInTheDocument();
    expect(screen.getByLabelText('Frames per VLM call override')).toHaveValue(4);
  });

  it('saves a partial override through the Protect stream-config endpoint', async () => {
    vi.mocked(apiClient.protect.updateCameraStreamConfig).mockResolvedValue({
      camera_id: 'cam-1',
      protect_camera_id: 'pcam-1',
      name: 'Test Camera',
      stream_config: { vlm_frames: 4, ring_enabled: true },
      effective_stream_config: resolved({ vlm_frames: 4, ring_enabled: true, inherited: false }),
    });
    const { user } = renderWithClient(<CameraStreamSettings camera={protectCamera()} />);
    await screen.findByTestId('stream-status-disabled');

    const saveButton = screen.getByRole('button', { name: 'Save overrides' });
    expect(saveButton).toBeDisabled();

    await user.type(screen.getByLabelText('Frames per VLM call override'), '4');
    await user.click(screen.getByRole('combobox', { name: 'Packet ring buffer override' }));
    await user.click(await screen.findByRole('option', { name: 'On' }));
    expect(screen.getByTestId('camera-stream-ring_enabled-state')).toHaveTextContent('Overridden');

    await user.click(saveButton);
    await waitFor(() =>
      expect(apiClient.protect.updateCameraStreamConfig).toHaveBeenCalledWith('ctrl-1', 'pcam-1', {
        vlm_frames: 4,
        ring_enabled: true,
      })
    );
    expect(apiClient.cameras.update).not.toHaveBeenCalled();
    // Status is re-fetched so effective values refresh.
    await waitFor(() => expect(apiClient.cameras.getStreamStatus).toHaveBeenCalledTimes(2));
  });

  it('keeps keys the card does not manage when saving another field (M1)', async () => {
    const stored = { trigger_source: 'protect_smart_detect', future_key: 9 } as never;
    vi.mocked(apiClient.protect.updateCameraStreamConfig).mockResolvedValue({
      camera_id: 'cam-1',
      protect_camera_id: 'pcam-1',
      name: 'Test Camera',
      stream_config: stored,
      effective_stream_config: resolved({ inherited: false }),
    });
    const { user } = renderWithClient(
      <CameraStreamSettings camera={protectCamera({ stream_config: { ring_enabled: true, future_key: 9 } as never })} />
    );
    await screen.findByTestId('stream-status-disabled');

    await user.type(screen.getByLabelText('Frames per VLM call override'), '4');
    await user.click(screen.getByRole('button', { name: 'Save overrides' }));
    await waitFor(() =>
      expect(apiClient.protect.updateCameraStreamConfig).toHaveBeenCalledWith('ctrl-1', 'pcam-1', {
        ring_enabled: true,
        vlm_frames: 4,
        future_key: 9,
      })
    );
  });

  it('saves the VLM frame offset override and keeps it on later saves', async () => {
    vi.mocked(apiClient.protect.updateCameraStreamConfig).mockResolvedValue({
      camera_id: 'cam-1',
      protect_camera_id: 'pcam-1',
      name: 'Test Camera',
      stream_config: { ring_enabled: true, vlm_anchor_offset_seconds: 3 },
      effective_stream_config: resolved({ inherited: false, vlm_anchor_offset_seconds: 3 }),
    });
    const { user } = renderWithClient(
      <CameraStreamSettings camera={protectCamera({ stream_config: { ring_enabled: true } })} />
    );
    await screen.findByTestId('stream-status-disabled');

    await user.type(screen.getByLabelText('VLM frame offset override'), '3');
    await user.click(screen.getByRole('button', { name: 'Save overrides' }));
    await waitFor(() =>
      expect(apiClient.protect.updateCameraStreamConfig).toHaveBeenCalledWith('ctrl-1', 'pcam-1', {
        ring_enabled: true,
        vlm_anchor_offset_seconds: 3,
      })
    );
  });

  it('rejects out-of-range overrides', async () => {
    const { user } = renderWithClient(<CameraStreamSettings camera={protectCamera()} />);
    await screen.findByTestId('stream-status-disabled');

    await user.type(screen.getByLabelText('VLM frame window override'), '11');
    expect(await screen.findByText('Enter a value from 0.5 to 10')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save overrides' })).toBeDisabled();
  });

  it('"Reset to inherited" sends null to clear the override', async () => {
    vi.mocked(apiClient.protect.updateCameraStreamConfig).mockResolvedValue({
      camera_id: 'cam-1',
      protect_camera_id: 'pcam-1',
      name: 'Test Camera',
      stream_config: null,
      effective_stream_config: resolved(),
    });
    const { user } = renderWithClient(
      <CameraStreamSettings camera={protectCamera({ stream_config: { vlm_frames: 4, stream_channel: 'high' } })} />
    );
    await screen.findByTestId('stream-status-disabled');

    await user.click(screen.getByRole('button', { name: 'Reset to inherited' }));
    expect(screen.getByTestId('camera-stream-vlm_frames-state')).toHaveTextContent('Inherited');
    expect(screen.getByTestId('camera-stream-stream_channel-state')).toHaveTextContent('Inherited');

    await user.click(screen.getByRole('button', { name: 'Save overrides' }));
    await waitFor(() =>
      expect(apiClient.protect.updateCameraStreamConfig).toHaveBeenCalledWith('ctrl-1', 'pcam-1', null)
    );
    // Nothing left to reset after the save.
    await waitFor(() => expect(screen.getByRole('button', { name: 'Reset to inherited' })).toBeDisabled());
  });

  it('clears a single field back to inherited while keeping the others', async () => {
    vi.mocked(apiClient.protect.updateCameraStreamConfig).mockResolvedValue({
      camera_id: 'cam-1',
      protect_camera_id: 'pcam-1',
      name: 'Test Camera',
      stream_config: { stream_channel: 'high' },
      effective_stream_config: resolved(),
    });
    const { user } = renderWithClient(
      <CameraStreamSettings camera={protectCamera({ stream_config: { vlm_frames: 4, stream_channel: 'high' } })} />
    );
    await screen.findByTestId('stream-status-disabled');

    await user.click(screen.getByRole('button', { name: 'Inherit default: Frames per VLM call' }));
    await user.click(screen.getByRole('button', { name: 'Save overrides' }));
    await waitFor(() =>
      expect(apiClient.protect.updateCameraStreamConfig).toHaveBeenCalledWith('ctrl-1', 'pcam-1', {
        stream_channel: 'high',
      })
    );
  });

  it('falls back to camera update when Protect IDs are missing', async () => {
    vi.mocked(apiClient.cameras.update).mockResolvedValue(
      protectCamera({ stream_config: { stream_channel: 'medium' } })
    );
    const { user } = renderWithClient(
      <CameraStreamSettings camera={protectCamera({ protect_controller_id: null, protect_camera_id: null })} />
    );
    await screen.findByTestId('stream-status-disabled');

    await user.click(screen.getByRole('combobox', { name: 'Detector channel override' }));
    const listbox = await screen.findByRole('listbox');
    await user.click(within(listbox).getByRole('option', { name: 'Medium' }));
    await user.click(screen.getByRole('button', { name: 'Save overrides' }));

    await waitFor(() =>
      expect(apiClient.cameras.update).toHaveBeenCalledWith('cam-1', { stream_config: { stream_channel: 'medium' } })
    );
    expect(apiClient.protect.updateCameraStreamConfig).not.toHaveBeenCalled();
  });

  it('renders live connected status with ring metrics', async () => {
    vi.mocked(apiClient.cameras.getStreamStatus).mockResolvedValue(activeStatus);
    renderWithClient(<CameraStreamSettings camera={protectCamera()} />);
    expect(await screen.findByTestId('stream-status-active')).toBeInTheDocument();
    expect(screen.getByTestId('stream-status-ring-bytes')).toHaveTextContent('12.0 MB');
  });

  it('shows an unavailable note instead of an error when status fails to load', async () => {
    vi.mocked(apiClient.cameras.getStreamStatus).mockRejectedValue(new Error('boom'));
    renderWithClient(<CameraStreamSettings camera={protectCamera()} />);
    expect(await screen.findByTestId('stream-status-unavailable')).toBeInTheDocument();
    expect(screen.queryByText('boom')).not.toBeInTheDocument();
  });

  it('is read-only for non-admins', async () => {
    authState.isAdmin = false;
    renderWithClient(<CameraStreamSettings camera={protectCamera({ stream_config: { vlm_frames: 4 } })} />);
    await screen.findByTestId('stream-status-disabled');

    expect(screen.getByTestId('stream-config-read-only')).toBeInTheDocument();
    expect(screen.getByLabelText('Frames per VLM call override')).toBeDisabled();
    expect(screen.queryByRole('button', { name: 'Save overrides' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Reset to inherited' })).not.toBeInTheDocument();
  });
});
