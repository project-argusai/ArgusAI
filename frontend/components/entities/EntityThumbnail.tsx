'use client';

import { useState } from 'react';
import { Car, HelpCircle, User } from 'lucide-react';
import { cn } from '@/lib/utils';

interface EntityThumbnailProps {
  entityType: string;
  /** Image candidates in priority order: event thumbnail, then gallery crops. */
  sources: Array<string | null | undefined>;
  alt: string;
  /** Entity list cards use absolute positioning and lazy loading. */
  card?: boolean;
}

function resolveUrl(url: string) {
  const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? '';
  return url.startsWith('http') ? url : `${apiUrl}${url}`;
}

/**
 * Shows the first image that loads. Retention deletes event thumbnail files
 * while leaving their paths on the entity, so a failed image falls back to a
 * reference-gallery crop and finally to an icon for the entity type.
 */
export function EntityThumbnail({ entityType, sources, alt, card = false }: EntityThumbnailProps) {
  const [failed, setFailed] = useState<ReadonlySet<string>>(() => new Set());

  const candidates = Array.from(
    new Set(sources.filter((s): s is string => !!s).map(resolveUrl))
  );
  const current = candidates.find((url) => !failed.has(url));

  const markFailed = (url: string) => {
    setFailed((prev) => {
      if (prev.has(url)) return prev;
      const next = new Set(prev);
      next.add(url);
      return next;
    });
  };

  if (current) {
    return (
      // eslint-disable-next-line @next/next/no-img-element
      <img
        key={current}
        src={current}
        alt={alt}
        {...(card
          ? { width: 320, height: 192, loading: 'lazy' as const, decoding: 'async' as const }
          : {})}
        className="w-full h-full object-cover"
        onError={() => markFailed(current)}
      />
    );
  }

  const iconClass = "w-12 h-12";
  const Icon = entityType === 'person' ? User : entityType === 'vehicle' ? Car : HelpCircle;
  return (
    <div
      data-testid="entity-thumbnail-placeholder"
      className={cn(
        'w-full h-full flex items-center justify-center bg-muted text-muted-foreground',
        card && 'absolute inset-0'
      )}
    >
      <Icon className={iconClass} aria-hidden="true" />
    </div>
  );
}
