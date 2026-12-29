/**
 * EntityGallerySection tests. Entity ids and crops here are fake.
 */

import React from 'react';
import { render, screen, waitFor, within, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { toast } from 'sonner';
import { EntityGallerySection, validateFacePhoto } from '@/components/entities/EntityGallerySection';
import { apiClient, ApiError } from '@/lib/api-client';

const authState = { isAdmin: true, isOperator: false };

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }));

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => authState,
}));

vi.mock('@/lib/api-client', async (orig) => {
  const actual = await orig<typeof import('@/lib/api-client')>();
  return {
    ...actual,
    apiClient: {
      ...actual.apiClient,
      entities: {
        ...actual.apiClient.entities,
        listGallery: vi.fn(),
        uploadGalleryPhoto: vi.fn(),
        deleteGalleryItem: vi.fn(),
        resetGallery: vi.fn(),
        galleryCropUrl: (entityId: string, itemId: string) =>
          `/api/v1/context/entities/${entityId}/gallery/${itemId}/crop`,
      },
    },
  };
});

const entities = apiClient.entities as unknown as Record<string, ReturnType<typeof vi.fn>>;

const faceItem = (id: string, extra: Record<string, unknown> = {}) => ({
  id,
  entity_id: 'person-1',
  kind: 'face',
  model_version: 'test-v1',
  source_event_id: null,
  source_observation_id: null,
  has_crop: true,
  created_at: '2026-12-01T12:00:00Z',
  ...extra,
});

function renderSection(entityType = 'person', entityId = 'person-1') {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <EntityGallerySection entityId={entityId} entityType={entityType} />
    </QueryClientProvider>
  );
}

function photo(name = 'face.jpg', type = 'image/jpeg', size?: number) {
  const file = new File(['fake-image-bytes'], name, { type });
  if (size !== undefined) Object.defineProperty(file, 'size', { value: size });
  return file;
}

describe('EntityGallerySection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    authState.isAdmin = true;
    authState.isOperator = false;
    entities.listGallery.mockResolvedValue({ entity_id: 'person-1', items: [] });
    entities.uploadGalleryPhoto.mockResolvedValue({ status: 'enrolled', items: [faceItem('g-new')] });
    entities.deleteGalleryItem.mockResolvedValue({ deleted_count: 1 });
    entities.resetGallery.mockResolvedValue({ deleted_count: 2 });
  });

  it('shows a loading skeleton first', async () => {
    let resolve!: (v: unknown) => void;
    entities.listGallery.mockReturnValue(new Promise((r) => { resolve = r; }));
    renderSection();
    expect(screen.getByTestId('entity-gallery-loading')).toBeInTheDocument();
    resolve({ entity_id: 'person-1', items: [] });
    expect(await screen.findByTestId('entity-gallery-empty')).toBeInTheDocument();
  });

  it('shows the empty state and upload tip for a person', async () => {
    renderSection();
    expect(await screen.findByTestId('entity-gallery-empty')).toHaveTextContent(/no reference crops yet/i);
    expect(screen.getByRole('button', { name: /upload face photo/i })).toBeInTheDocument();
    expect(
      screen.getByText('Use a clear, front-facing photo of one person. 3–5 angles work best.')
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /reset gallery/i })).not.toBeInTheDocument();
  });

  it('renders crops with source labels, dates, and cookie-served image URLs', async () => {
    entities.listGallery.mockResolvedValue({
      entity_id: 'person-1',
      items: [faceItem('g-1'), faceItem('g-2', { source_event_id: 'evt-x', source_observation_id: 'obs-x' })],
    });
    renderSection();
    const cards = await screen.findAllByTestId('entity-gallery-item');
    expect(cards).toHaveLength(2);
    expect(within(cards[0]).getByText('Uploaded photo')).toBeInTheDocument();
    expect(within(cards[1]).getByText('From event')).toBeInTheDocument();
    const img = within(cards[0]).getByRole('img');
    expect(img).toHaveAttribute('src', '/api/v1/context/entities/person-1/gallery/g-1/crop');
    expect(within(cards[0]).getByText('12/1/2026')).toBeInTheDocument();
  });

  it('uploads a chosen photo and refreshes the gallery', async () => {
    const user = userEvent.setup();
    renderSection();
    await screen.findByTestId('entity-gallery-empty');
    entities.listGallery.mockResolvedValue({ entity_id: 'person-1', items: [faceItem('g-new')] });
    const input = screen.getByLabelText('Upload face photo') as HTMLInputElement;
    const file = photo();
    await user.upload(input, file);
    await waitFor(() => expect(entities.uploadGalleryPhoto).toHaveBeenCalledWith('person-1', file));
    expect(await screen.findByText('Uploaded photo')).toBeInTheDocument();
    expect(toast.success).toHaveBeenCalled();
  });

  it('uploads a dropped photo', async () => {
    renderSection();
    await screen.findByTestId('entity-gallery-empty');
    const file = photo('drop.png', 'image/png');
    fireEvent.drop(screen.getByTestId('entity-gallery-dropzone'), {
      dataTransfer: { files: [file] },
    });
    await waitFor(() => expect(entities.uploadGalleryPhoto).toHaveBeenCalledWith('person-1', file));
  });

  it.each([
    ['No clear face was found in that photo. Use a front-facing, well-lit photo where the face is large in the frame.', 422],
    ['2 faces were found in that photo. Use a photo with only one person in frame so the right person is enrolled.', 422],
  ])('shows the server error inline: %s', async (detail, status) => {
    const user = userEvent.setup();
    entities.uploadGalleryPhoto.mockRejectedValue(new ApiError(detail, status));
    renderSection();
    await screen.findByTestId('entity-gallery-empty');
    await user.upload(screen.getByLabelText('Upload face photo'), photo());
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(detail);
    expect(toast.error).toHaveBeenCalledWith('Could not upload photo', { description: detail });
  });

  it('rejects unsupported or oversize files before uploading', async () => {
    const user = userEvent.setup({ applyAccept: false });
    renderSection();
    await screen.findByTestId('entity-gallery-empty');
    await user.upload(screen.getByLabelText('Upload face photo'), photo('anim.gif', 'image/gif'));
    expect(await screen.findByRole('alert')).toHaveTextContent(/JPEG, PNG, or WebP/);
    expect(entities.uploadGalleryPhoto).not.toHaveBeenCalled();

    expect(validateFacePhoto(photo('big.jpg', 'image/jpeg', 11 * 1024 * 1024))).toMatch(/10 MB/);
    expect(validateFacePhoto(photo())).toBeNull();
  });

  it('deletes a single crop', async () => {
    const user = userEvent.setup();
    entities.listGallery.mockResolvedValue({ entity_id: 'person-1', items: [faceItem('g-1')] });
    renderSection();
    await screen.findByTestId('entity-gallery-item');
    entities.listGallery.mockResolvedValue({ entity_id: 'person-1', items: [] });
    await user.click(screen.getByRole('button', { name: /remove reference crop 1/i }));
    await waitFor(() => expect(entities.deleteGalleryItem).toHaveBeenCalledWith('person-1', 'g-1'));
    expect(await screen.findByTestId('entity-gallery-empty')).toBeInTheDocument();
  });

  it('resets the gallery only after confirmation', async () => {
    const user = userEvent.setup();
    entities.listGallery.mockResolvedValue({
      entity_id: 'person-1',
      items: [faceItem('g-1'), faceItem('g-2')],
    });
    renderSection();
    await screen.findAllByTestId('entity-gallery-item');
    await user.click(screen.getByRole('button', { name: /reset gallery/i }));
    const dialog = await screen.findByRole('alertdialog');
    expect(entities.resetGallery).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole('button', { name: /cancel/i }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    expect(entities.resetGallery).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: /reset gallery/i }));
    const dialog2 = await screen.findByRole('alertdialog');
    entities.listGallery.mockResolvedValue({ entity_id: 'person-1', items: [] });
    await user.click(within(dialog2).getByRole('button', { name: /reset gallery/i }));
    await waitFor(() => expect(entities.resetGallery).toHaveBeenCalledWith('person-1'));
  });

  it('lets operators upload and delete but not reset', async () => {
    authState.isAdmin = false;
    authState.isOperator = true;
    entities.listGallery.mockResolvedValue({ entity_id: 'person-1', items: [faceItem('g-1')] });
    renderSection();
    await screen.findByTestId('entity-gallery-item');
    expect(screen.getByRole('button', { name: /upload face photo/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /remove reference crop 1/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /reset gallery/i })).not.toBeInTheDocument();
  });

  it('is read-only for viewers', async () => {
    authState.isAdmin = false;
    authState.isOperator = false;
    entities.listGallery.mockResolvedValue({ entity_id: 'person-1', items: [faceItem('g-1')] });
    renderSection();
    await screen.findByTestId('entity-gallery-item');
    expect(screen.queryByRole('button', { name: /upload face photo/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /remove reference crop/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /reset gallery/i })).not.toBeInTheDocument();
  });

  it('shows vehicle crops without an upload control', async () => {
    entities.listGallery.mockResolvedValue({
      entity_id: 'veh-1',
      items: [faceItem('v-1', { kind: 'vehicle', entity_id: 'veh-1', source_event_id: 'evt-y' })],
    });
    renderSection('vehicle', 'veh-1');
    await screen.findByTestId('entity-gallery-item');
    expect(screen.getByText('From event')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /upload face photo/i })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /remove reference crop 1/i })).toBeInTheDocument();
  });

  it('hides the section for vehicles without crops and for unknown entities', async () => {
    entities.listGallery.mockResolvedValue({ entity_id: 'veh-1', items: [] });
    const { container } = renderSection('vehicle', 'veh-1');
    await waitFor(() => expect(entities.listGallery).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByTestId('entity-gallery-section')).not.toBeInTheDocument());
    expect(container).toBeTruthy();

    entities.listGallery.mockClear();
    renderSection('unknown', 'unk-1');
    expect(entities.listGallery).not.toHaveBeenCalled();
  });
});
