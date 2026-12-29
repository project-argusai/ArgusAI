import React from 'react';
import { render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, it, expect, vi } from 'vitest';
import { EntityCard } from '@/components/entities/EntityCard';
import { TooltipProvider } from '@/components/ui/tooltip';
import type { IEntity } from '@/types/entity';

const eventThumb = '/api/v1/thumbnails/2025-01-01/event.jpg';
const galleryThumb = '/api/v1/context/entities/entity-a/gallery/crop-a/crop';

function makeEntity(overrides: Partial<IEntity> = {}): IEntity {
  return {
    id: 'entity-a',
    entity_type: 'person',
    name: 'Test entity',
    thumbnail_path: null,
    first_seen_at: '2025-01-01T10:00:00Z',
    last_seen_at: '2025-01-01T10:00:00Z',
    occurrence_count: 3,
    ...overrides,
  };
}

function setup(entity: IEntity) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = (e: IEntity) => (
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <EntityCard entity={e} thumbnailUrl={e.thumbnail_path} onClick={vi.fn()} />
      </TooltipProvider>
    </QueryClientProvider>
  );
  const view = render(ui(entity));
  return { ...view, update: (e: IEntity) => view.rerender(ui(e)) };
}

const image = () => screen.queryByRole('img', { name: 'Test entity thumbnail' });

describe('EntityCard thumbnails', () => {
  it('prefers the event thumbnail over a gallery crop', () => {
    setup(makeEntity({ thumbnail_path: eventThumb, gallery_thumbnail_url: galleryThumb }));
    expect(image()).toHaveAttribute('src', eventThumb);
    expect(screen.queryByTestId('entity-thumbnail-placeholder')).not.toBeInTheDocument();
  });

  it('uses the gallery crop when there is no event thumbnail', () => {
    setup(makeEntity({ gallery_thumbnail_url: galleryThumb }));
    expect(image()).toHaveAttribute('src', galleryThumb);
  });

  it('falls back from an expired event thumbnail to the gallery crop, then to a placeholder', () => {
    setup(makeEntity({ thumbnail_path: eventThumb, gallery_thumbnail_url: galleryThumb }));

    fireEvent.error(image()!);
    expect(image()).toHaveAttribute('src', galleryThumb);
    expect(image()).toBeVisible();

    fireEvent.error(image()!);
    expect(image()).not.toBeInTheDocument();
    const placeholder = screen.getByTestId('entity-thumbnail-placeholder');
    expect(placeholder).toHaveClass('bg-muted');
    expect(placeholder.querySelector('svg.lucide-user')).toBeInTheDocument();
  });

  it.each([
    ['person', 'svg.lucide-user'],
    ['vehicle', 'svg.lucide-car'],
    ['unknown', 'svg.lucide-circle-help'],
  ])('shows a muted placeholder for a %s with no images', (type, icon) => {
    setup(makeEntity({ entity_type: type, thumbnail_path: eventThumb }));
    fireEvent.error(image()!);

    expect(image()).not.toBeInTheDocument();
    const placeholder = screen.getByTestId('entity-thumbnail-placeholder');
    expect(placeholder).toHaveClass('bg-muted');
    expect(placeholder.querySelector(icon)).toBeInTheDocument();
  });

  it('shows a placeholder when neither thumbnail exists', () => {
    setup(makeEntity({ entity_type: 'vehicle' }));
    expect(image()).not.toBeInTheDocument();
    expect(
      screen.getByTestId('entity-thumbnail-placeholder').querySelector('svg.lucide-car')
    ).toBeInTheDocument();
  });

  it('shows a new event thumbnail after the previous one failed', () => {
    const entity = makeEntity({ thumbnail_path: eventThumb });
    const view = setup(entity);
    fireEvent.error(image()!);
    expect(image()).not.toBeInTheDocument();

    view.update({ ...entity, thumbnail_path: '/api/v1/thumbnails/2025-02-01/new.jpg' });
    expect(image()).toHaveAttribute('src', '/api/v1/thumbnails/2025-02-01/new.jpg');
    expect(image()).toBeVisible();
  });
});
