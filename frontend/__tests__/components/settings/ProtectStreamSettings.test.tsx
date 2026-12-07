/**
 * ProtectStreamSettings (#691 Phase 3 PR4): global Protect stream defaults.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

import { ProtectStreamSettings } from '@/components/settings/ProtectStreamSettings';
import { apiClient } from '@/lib/api-client';

const authState = { isAdmin: true };

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => authState,
}));

vi.mock('@/lib/api-client', () => ({
  apiClient: {
    settings: {
      get: vi.fn(),
      update: vi.fn(),
    },
  },
}));

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}));

const baseSettings = {
  system_name: 'ArgusAI',
  protect_stream_channel: 'medium',
  protect_stream_sample_fps: 1.5,
  protect_stream_mode: null,
  protect_ring_enabled: true,
  protect_ring_seconds: null,
  vlm_frames: 4,
  vlm_window_seconds: null,
  vlm_anchor_offset_seconds: null,
};

function renderSettings() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0, staleTime: 0 }, mutations: { retry: false } },
  });
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={queryClient}>
      <ProtectStreamSettings />
    </QueryClientProvider>
  );
  return { user };
}

describe('ProtectStreamSettings', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    authState.isAdmin = true;
    vi.mocked(apiClient.settings.get).mockResolvedValue(baseSettings as never);
    vi.mocked(apiClient.settings.update).mockImplementation(async (payload) => ({ ...baseSettings, ...payload }) as never);
  });

  it('renders all 8 fields with overridden vs .env default state', async () => {
    renderSettings();
    expect(await screen.findByText('Protect Stream Defaults')).toBeInTheDocument();

    expect(screen.getByTestId('protect-stream-stream_channel-state')).toHaveTextContent('Overridden');
    expect(screen.getByTestId('protect-stream-sample_fps-state')).toHaveTextContent('Overridden');
    expect(screen.getByTestId('protect-stream-mode-state')).toHaveTextContent('.env default');
    expect(screen.getByTestId('protect-stream-ring_enabled-state')).toHaveTextContent('Overridden');
    expect(screen.getByTestId('protect-stream-ring_seconds-state')).toHaveTextContent('.env default');
    expect(screen.getByTestId('protect-stream-vlm_frames-state')).toHaveTextContent('Overridden');
    expect(screen.getByTestId('protect-stream-vlm_window_seconds-state')).toHaveTextContent('.env default');
    expect(screen.getByTestId('protect-stream-vlm_anchor_offset_seconds-state')).toHaveTextContent('.env default');

    expect(screen.getByLabelText('Sample rate')).toHaveValue(1.5);
    expect(screen.getByLabelText('Frames per VLM call')).toHaveValue(4);
    expect(screen.getByLabelText('Ring depth')).toHaveValue(null);
    expect(screen.getByText(/Continuous applies only to the Low motion\/detector loop/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save Changes' })).toBeDisabled();
  });

  it('blocks saving out-of-range values', async () => {
    const { user } = renderSettings();
    const ring = await screen.findByLabelText('Ring depth');

    await user.type(ring, '31');
    expect(await screen.findByText('Enter a whole number from 2 to 30')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save Changes' })).toBeDisabled();

    await user.clear(ring);
    await user.type(ring, '12');
    expect(screen.queryByText('Enter a whole number from 2 to 30')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save Changes' })).toBeEnabled();

    const frames = screen.getByLabelText('Frames per VLM call');
    await user.clear(frames);
    await user.type(frames, '9');
    expect(await screen.findByText('Enter a whole number from 1 to 8')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save Changes' })).toBeDisabled();
    expect(apiClient.settings.update).not.toHaveBeenCalled();
  });

  it('sends explicit null to reset a field to the .env default and omits untouched fields', async () => {
    const { user } = renderSettings();
    await screen.findByLabelText('Sample rate');

    // Reset sample rate to the .env default via its reset button.
    await user.click(screen.getByRole('button', { name: 'Use .env default: Sample rate' }));
    expect(screen.getByTestId('protect-stream-sample_fps-state')).toHaveTextContent('.env default');

    // Set a new override for ring depth.
    await user.type(screen.getByLabelText('Ring depth'), '12');

    // Switch the detector mode to continuous.
    await user.click(screen.getByRole('combobox', { name: 'Detector mode' }));
    await user.click(await screen.findByRole('option', { name: 'Continuous (detector loop only)' }));

    await user.click(screen.getByRole('button', { name: 'Save Changes' }));

    await waitFor(() => expect(apiClient.settings.update).toHaveBeenCalledTimes(1));
    expect(apiClient.settings.update).toHaveBeenCalledWith({
      protect_stream_sample_fps: null,
      protect_ring_seconds: 12,
      protect_stream_mode: 'continuous',
    });
  });

  it('resets a select override to the .env default with explicit null', async () => {
    const { user } = renderSettings();
    await screen.findByLabelText('Sample rate');

    await user.click(screen.getByRole('combobox', { name: 'Packet ring buffer' }));
    const listbox = await screen.findByRole('listbox');
    await user.click(within(listbox).getByRole('option', { name: 'Use .env default' }));

    await user.click(screen.getByRole('button', { name: 'Save Changes' }));
    await waitFor(() => expect(apiClient.settings.update).toHaveBeenCalledWith({ protect_ring_enabled: null }));
  });

  it('"Reset all to .env defaults" clears only the stored overrides', async () => {
    const { user } = renderSettings();
    await screen.findByLabelText('Sample rate');

    await user.click(screen.getByRole('button', { name: 'Reset all to .env defaults' }));
    await user.click(screen.getByRole('button', { name: 'Save Changes' }));

    await waitFor(() =>
      expect(apiClient.settings.update).toHaveBeenCalledWith({
        protect_stream_channel: null,
        protect_stream_sample_fps: null,
        protect_ring_enabled: null,
        vlm_frames: null,
      })
    );
  });

  it('does not fetch or allow edits for non-admins', async () => {
    authState.isAdmin = false;
    renderSettings();
    expect(
      await screen.findByText('Only administrators can view or change the global Protect stream defaults.')
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save Changes' })).not.toBeInTheDocument();
    expect(apiClient.settings.get).not.toHaveBeenCalled();
  });
});
