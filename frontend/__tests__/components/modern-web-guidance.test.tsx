import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { EventCard } from '@/components/events/EventCard';
import { DoorbellEventCard } from '@/components/events/DoorbellEventCard';
import type { IEvent } from '@/types/event';

vi.mock('@/components/events/FrameGalleryModal', () => ({
  FrameGalleryModal: () => null,
}));
vi.mock('@/components/video/VideoPlayerModal', () => ({
  VideoPlayerModal: () => null,
}));
vi.mock('@/components/events/EventEntities', () => ({
  EventEntities: () => null,
}));
vi.mock('@/components/events/LikelyVehicleGuess', () => ({
  LikelyVehicleGuess: () => null,
}));
vi.mock('@/components/events/FeedbackButtons', () => ({
  FeedbackButtons: () => null,
}));

const baseEvent: IEvent = {
  id: 'evt-1',
  camera_id: 'cam-1',
  camera_name: 'Driveway',
  timestamp: new Date().toISOString(),
  description: 'A person walked past the driveway.',
  confidence: 92,
  objects_detected: ['person'],
  thumbnail_path: '/api/v1/thumbnails/2026-12-21/evt-1.jpg',
  thumbnail_base64: null,
  alert_triggered: false,
  created_at: new Date().toISOString(),
};

function renderWithQuery(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe('Modern Web Guidance: keyboard cards & image priority', () => {
  it('EventCard opens details with Enter/Space and lazy-loads non-priority thumbnails', () => {
    const onClick = vi.fn();
    renderWithQuery(<EventCard event={baseEvent} onClick={onClick} />);

    const card = screen.getByRole('button', { name: /view details for driveway event/i });
    fireEvent.keyDown(card, { key: 'Enter' });
    fireEvent.keyDown(card, { key: ' ' });
    expect(onClick).toHaveBeenCalledTimes(2);

    const img = screen.getByAltText('Event thumbnail');
    expect(img).toHaveAttribute('loading', 'lazy');
    expect(img).toHaveAttribute('decoding', 'async');
    expect(img).toHaveAttribute('width', '320');
    expect(img).toHaveAttribute('height', '192');
    expect(img).not.toHaveAttribute('fetchpriority');
  });

  it('EventCard elevates priority thumbnails without lazy loading', () => {
    renderWithQuery(<EventCard event={baseEvent} onClick={vi.fn()} priority />);

    const img = screen.getByAltText('Event thumbnail');
    expect(img).not.toHaveAttribute('loading');
    expect(img).toHaveAttribute('fetchpriority', 'high');
    expect(img).toHaveAttribute('decoding', 'async');
  });

  it('DoorbellEventCard is keyboard-accessible and sets thumbnail hints', () => {
    const onClick = vi.fn();
    renderWithQuery(
      <DoorbellEventCard
        event={{ ...baseEvent, is_doorbell_ring: true }}
        onClick={onClick}
        priority
      />
    );

    const card = screen.getByRole('button', { name: /view doorbell event details for driveway/i });
    fireEvent.keyDown(card, { key: 'Enter' });
    expect(onClick).toHaveBeenCalledTimes(1);

    const img = screen.getByAltText('Doorbell event thumbnail');
    expect(img).toHaveAttribute('fetchpriority', 'high');
    expect(img).not.toHaveAttribute('loading');
    expect(img).toHaveAttribute('width', '320');
    expect(img).toHaveAttribute('height', '192');
  });
});
