import React from 'react';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { EntityDetail } from '@/components/entities/EntityDetail';
import { TooltipProvider } from '@/components/ui/tooltip';
import { apiClient } from '@/lib/api-client';
import type { IEntity } from '@/types/entity';

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ isAdmin: true, isOperator: true }),
}));

vi.mock('@/lib/api-client', async (orig) => {
  const actual = await orig<typeof import('@/lib/api-client')>();
  return {
    ...actual,
    apiClient: {
      ...actual.apiClient,
      entities: {
        ...actual.apiClient.entities,
        get: vi.fn(),
        listGallery: vi.fn(),
      },
    },
  };
});

const eventThumb = '/api/v1/thumbnails/2025-01-01/event.jpg';
const crop = (id: string) => `/api/v1/context/entities/entity-a/gallery/${id}/crop`;

const entity: IEntity = {
  id: 'entity-a',
  entity_type: 'person',
  name: 'Test person',
  thumbnail_path: null,
  first_seen_at: '2025-01-01T10:00:00Z',
  last_seen_at: '2025-01-01T10:00:00Z',
  occurrence_count: 3,
};

let client: QueryClient;

function setup(options: {
  thumbnail?: string | null;
  eventThumbnail?: string | null;
  items?: Array<{ id: string; has_crop: boolean; created_at: string; kind?: string }>;
}) {
  const recent = options.eventThumbnail
    ? [{
        id: 'event-a',
        timestamp: '2025-01-01T10:00:00Z',
        description: 'Test event',
        thumbnail_url: options.eventThumbnail,
        camera_id: 'camera-test',
        similarity_score: 1,
      }]
    : [];
  vi.mocked(apiClient.entities.get).mockResolvedValue({
    ...entity,
    thumbnail_path: options.thumbnail ?? null,
    notes: null,
    is_vip: false,
    is_blocked: false,
    recent_events: recent,
  } as never);
  vi.mocked(apiClient.entities.listGallery).mockResolvedValue({
    entity_id: 'entity-a',
    items: (options.items ?? []).map((item) => ({
      entity_id: 'entity-a',
      kind: 'face',
      model_version: 'test',
      ...item,
    })),
  } as never);

  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <EntityDetail entity={entity} open onClose={vi.fn()} onDelete={vi.fn()} />
      </TooltipProvider>
    </QueryClientProvider>
  );
}

const twoItems = [
  { id: 'old', has_crop: true, created_at: '2025-01-02T10:00:00Z' },
  { id: 'new', has_crop: true, created_at: '2025-01-03T10:00:00Z' },
  { id: 'missing', has_crop: false, created_at: '2025-01-04T10:00:00Z' },
];

describe('EntityDetail header thumbnail', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true,
      json: async () => ({ entity_id: 'entity-a', events: [], total: 0, page: 1, limit: 50, has_more: false }),
    })));
  });

  afterEach(() => {
    cleanup();
    client.clear();
    vi.unstubAllGlobals();
  });

  it('uses the newest face crop and tries the next crop if it fails', async () => {
    setup({ items: twoItems });
    const header = await screen.findByAltText('Test person');
    expect(header).toHaveAttribute('src', crop('new'));

    fireEvent.error(header);
    expect(screen.getByAltText('Test person')).toHaveAttribute('src', crop('old'));

    fireEvent.error(screen.getByAltText('Test person'));
    expect(screen.getByTestId('entity-thumbnail-placeholder')).toBeInTheDocument();
    expect(apiClient.entities.listGallery).toHaveBeenCalledTimes(1);
  });

  it('prefers the event thumbnail and falls back to the gallery when it fails', async () => {
    setup({ eventThumbnail: eventThumb, items: twoItems });
    const header = await screen.findByAltText('Test person');
    expect(header).toHaveAttribute('src', eventThumb);
    await waitFor(() => expect(apiClient.entities.listGallery).toHaveBeenCalled());

    await waitFor(() => {
      expect(client.getQueryData(['entities', 'entity-a', 'gallery'])).toBeDefined();
    });
    fireEvent.error(screen.getByAltText('Test person'));
    expect(await screen.findByAltText('Test person')).toHaveAttribute('src', crop('new'));
  });

  it('shows a placeholder when the stored thumbnail is broken and the gallery is empty', async () => {
    setup({ thumbnail: eventThumb });
    fireEvent.error(await screen.findByAltText('Test person'));
    const placeholder = await screen.findByTestId('entity-thumbnail-placeholder');
    expect(placeholder.querySelector('svg.lucide-user')).toBeInTheDocument();
  });
});
