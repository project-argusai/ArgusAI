import React from 'react';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { EntityDetail } from '@/components/entities/EntityDetail';
import { TooltipProvider } from '@/components/ui/tooltip';
import { apiClient } from '@/lib/api-client';
import type { IEntity } from '@/types/entity';

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ isAdmin: true, isOperator: true }),
}));

vi.mock('@/lib/api-client', () => ({
  apiClient: {
    entities: {
      get: vi.fn(),
      update: vi.fn(),
      getAlertRules: vi.fn().mockResolvedValue({ rules: [] }),
    },
  },
}));

const makeEntity = (id: string, occurrenceCount: number): IEntity => ({
  id,
  entity_type: 'unknown',
  name: 'Test entity',
  first_seen_at: '2024-01-15T10:30:00Z',
  last_seen_at: '2024-06-20T14:45:00Z',
  occurrence_count: occurrenceCount,
});

const makeEvent = (n: number) => ({
  id: `event-${n}`,
  timestamp: '2024-06-20T14:45:00Z',
  description: `Test sighting ${n}`,
  thumbnail_url: null,
  camera_id: 'camera-test',
  similarity_score: 0.9,
});

type EntityState = {
  occurrences: number;
  events: ReturnType<typeof makeEvent>[];
  total?: number;
};

let states: Record<string, EntityState>;
let fetchMock: ReturnType<typeof vi.fn>;
let queryClient: QueryClient;

const json = (body: unknown, ok = true) =>
  ({ ok, status: ok ? 200 : 500, json: async () => body }) as Response;

function respond(url: string, init?: RequestInit): Response {
  if (init?.method === 'DELETE') {
    const s = states['entity-a'];
    s.events = s.events.slice(1);
    s.occurrences -= 1;
    return json({ success: true, message: 'Removed', entities: [] });
  }
  const parsed = new URL(url, 'http://localhost');
  const id = parsed.pathname.split('/').slice(-2, -1)[0];
  const s = states[id];
  return json({
    entity_id: id,
    events: s.events.slice(0, 50),
    total: s.total ?? s.events.length,
    page: 1,
    limit: 50,
    has_more: (s.total ?? s.events.length) > 50,
  });
}

function ui(id = 'entity-a') {
  return (
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <EntityDetail
          entity={makeEntity(id, states[id].occurrences)}
          open={true}
          onClose={vi.fn()}
          onDelete={vi.fn()}
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
}

const eventsTab = (name: string | RegExp) => screen.findByRole('tab', { name });

describe('EntityDetail events count', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    states = { 'entity-a': { occurrences: 20, events: [] } };
    queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    vi.mocked(apiClient.entities.get).mockImplementation(async (id: string) =>
      ({
        ...makeEntity(id, states[id].occurrences),
        notes: null,
        is_vip: false,
        is_blocked: false,
        thumbnail_path: null,
        recent_events: [],
      }) as never
    );
    fetchMock = vi.fn(async (url: string, init?: RequestInit) => respond(String(url), init));
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    cleanup();
    queryClient.clear();
    vi.unstubAllGlobals();
  });

  it('shows zero linked events and explains expired events while keeping lifetime occurrences', async () => {
    render(ui());

    expect(await eventsTab('Events (0)')).toBeInTheDocument();
    expect(
      await screen.findByText(
        '20 sightings recorded. Older events have expired under the retention policy.'
      )
    ).toBeInTheDocument();
    expect(screen.queryByText('No events linked to this entity.')).not.toBeInTheDocument();

    const header = screen.getByText('20').closest('p');
    expect(header).toHaveTextContent('20 occurrences');
    // The tab and the list share one request.
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('uses singular wording for a single expired sighting', async () => {
    states['entity-a'].occurrences = 1;
    render(ui());

    expect(
      await screen.findByText(
        '1 sighting recorded. Older events have expired under the retention policy.'
      )
    ).toBeInTheDocument();
    expect(await eventsTab('Events (0)')).toBeInTheDocument();
  });

  it('shows the original empty message when the entity has never been seen', async () => {
    states['entity-a'].occurrences = 0;
    render(ui());

    expect(await eventsTab('Events (0)')).toBeInTheDocument();
    expect(await screen.findByText('No events linked to this entity.')).toBeInTheDocument();
    expect(screen.queryByText(/retention policy/)).not.toBeInTheDocument();
  });

  it('shows the linked total rather than the lifetime count and keeps it across tabs', async () => {
    states['entity-a'] = { occurrences: 27, events: [makeEvent(1), makeEvent(2)] };
    render(ui());

    expect(await eventsTab('Events (2)')).toBeInTheDocument();
    expect(await screen.findByText('Test sighting 1')).toBeInTheDocument();

    fireEvent.mouseDown(screen.getByRole('tab', { name: 'Alert Rules' }), { button: 0 });
    expect(await screen.findByText('No alert rules configured for this entity')).toBeInTheDocument();
    expect(await eventsTab('Events (2)')).toBeInTheDocument();
  });

  it('uses the total across all pages, not just the loaded page', async () => {
    states['entity-a'] = { occurrences: 200, events: [makeEvent(1)], total: 120 };
    render(ui());

    expect(await eventsTab('Events (120)')).toBeInTheDocument();
  });

  it('does not show a count while events are loading', async () => {
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      await pending;
      return respond(String(url), init);
    });

    render(ui());
    expect(await eventsTab('Events')).toBeInTheDocument();
    expect(screen.queryByRole('tab', { name: 'Events (20)' })).not.toBeInTheDocument();
    expect(screen.queryByText(/retention policy/)).not.toBeInTheDocument();

    release();
    expect(await eventsTab('Events (0)')).toBeInTheDocument();
  });

  it('does not claim events expired when loading events fails', async () => {
    fetchMock.mockImplementation(async () => json({}, false));
    render(ui());

    expect(await screen.findByText('Failed to load events. Please try again.')).toBeInTheDocument();
    expect(await eventsTab('Events')).toBeInTheDocument();
    expect(screen.queryByText(/retention policy/)).not.toBeInTheDocument();
  });

  it('updates the count after unlinking events', async () => {
    states['entity-a'] = { occurrences: 6, events: [makeEvent(1), makeEvent(2)] };
    render(ui());
    expect(await eventsTab('Events (2)')).toBeInTheDocument();

    fireEvent.click((await screen.findAllByTitle('Remove event from entity'))[0]);
    fireEvent.click(await screen.findByRole('button', { name: /^(Remove|Remove Event)$/i }));

    await waitFor(() => {
      expect(screen.getByRole('tab', { name: 'Events (1)' })).toBeInTheDocument();
    });
  });

  it('shows the count for the currently selected entity', async () => {
    states['entity-a'] = { occurrences: 5, events: [makeEvent(1), makeEvent(2)] };
    states['entity-b'] = { occurrences: 9, events: [] };
    const view = render(ui('entity-a'));
    expect(await eventsTab('Events (2)')).toBeInTheDocument();

    view.rerender(ui('entity-b'));
    expect(await eventsTab('Events (0)')).toBeInTheDocument();
    expect(
      await screen.findByText(
        '9 sightings recorded. Older events have expired under the retention policy.'
      )
    ).toBeInTheDocument();
  });
});
