/**
 * EntityDetail component - modal/dialog showing entity info and events (Story P4-3.6, P9-4.2, P15-1, P16-3.4)
 * AC6: Click entity opens detail view
 * AC7: Shows occurrence history with thumbnails and timestamps
 * AC14: Shows thumbnail from most recent event
 * P9-4.2: Shows paginated event list
 * P15-1.1: Modal scrolling fix for long event lists
 * P15-1.3: Event click opens event detail modal
 * P15-1.4: Back navigation preserves entity modal state
 * P16-3.4: Edit button in header opens EntityEditModal
 */

'use client';

import { useState, useCallback, useRef } from 'react';
import { formatDistanceToNow } from 'date-fns';
import { User, Car, HelpCircle, Trash2, Pencil } from 'lucide-react';
import { EventDetailModal } from '@/components/events/EventDetailModal';
import { EntityEditModal, type EntityEditData } from './EntityEditModal';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import type { IEvent } from '@/types/event';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { useEntity, useEntityEvents, useEntityGallery, ENTITY_EVENTS_PAGE_SIZE } from '@/hooks/useEntities';
import { EntityNameEdit } from './EntityNameEdit';
import { EntityEventList } from './EntityEventList';
import { EntityAlertRules } from './EntityAlertRules';
import { EntityGallerySection } from './EntityGallerySection';
import { EntityThumbnail } from './EntityThumbnail';
import { apiClient } from '@/lib/api-client';
import { entityHasResolvedLabel, getEntityDisplayName } from '@/lib/entity-display-name';
import { cn } from '@/lib/utils';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import type { IEntity } from '@/types/entity';
import { parseApiDate } from '@/lib/datetime';

interface EntityDetailProps {
  /** The entity to display (basic info from list) */
  entity: IEntity | null;
  /** Whether the dialog is open */
  open: boolean;
  /** Callback when dialog is closed */
  onClose: () => void;
  /** Callback when delete is requested */
  onDelete: (entity: IEntity) => void;
}

/**
 * Get icon for entity type
 */
function getEntityTypeIcon(entityType: string) {
  switch (entityType) {
    case 'person':
      return <User className="h-4 w-4" />;
    case 'vehicle':
      return <Car className="h-4 w-4" />;
    default:
      return <HelpCircle className="h-4 w-4" />;
  }
}

/**
 * EntityDetail dialog component
 */
export function EntityDetail({
  entity,
  open,
  onClose,
  onDelete,
}: EntityDetailProps) {
  // P15-1.3: State for nested event detail modal
  const [selectedEvent, setSelectedEvent] = useState<IEvent | null>(null);
  const [isEventDetailOpen, setIsEventDetailOpen] = useState(false);

  // P16-3.4: State for entity edit modal
  const [isEditModalOpen, setIsEditModalOpen] = useState(false);

  // P15-1.4: Preserve scroll position when navigating back
  const scrollPositionRef = useRef<number>(0);

  // Fetch full entity detail with recent events
  const { data: entityDetail, isLoading } = useEntity(entity?.id ?? null, 20);

  // Shared with EntityEventList's first page. The total counts only linked
  // events still on file; occurrence_count is the lifetime sighting count.
  const { data: entityEvents, isError: isEntityEventsError } = useEntityEvents(
    open && entityDetail ? entityDetail.id : null,
    1,
    ENTITY_EVENTS_PAGE_SIZE
  );
  const linkedEventCount =
    !isEntityEventsError && typeof entityEvents?.total === 'number'
      ? entityEvents.total
      : null;

  // P15-1.3: Handle event click from EntityEventList
  const handleEventClick = useCallback((eventId: string, event?: IEvent) => {
    // Store scroll position before opening event detail
    const scrollContainer = document.querySelector('[data-entity-events-scroll]');
    if (scrollContainer) {
      scrollPositionRef.current = scrollContainer.scrollTop;
    }

    if (event) {
      setSelectedEvent(event);
      setIsEventDetailOpen(true);
    }
  }, []);

  // P15-1.4: Handle closing event detail modal
  const handleEventDetailClose = useCallback(() => {
    setIsEventDetailOpen(false);
    setSelectedEvent(null);

    // Restore scroll position after closing
    requestAnimationFrame(() => {
      const scrollContainer = document.querySelector('[data-entity-events-scroll]');
      if (scrollContainer) {
        scrollContainer.scrollTop = scrollPositionRef.current;
      }
    });
  }, []);

  // Shares the gallery query already used by EntityGallerySection.
  const gallerySupported =
    entityDetail?.entity_type === 'person' || entityDetail?.entity_type === 'vehicle';
  const { data: galleryData } = useEntityGallery(entityDetail?.id ?? null, open && gallerySupported);

  const preferredKind = entityDetail?.entity_type === 'person' ? 'face' : 'vehicle';
  const galleryUrls = (galleryData?.items ?? [])
    .filter((item) => item.has_crop)
    .slice()
    .sort((a, b) => {
      const kindOrder = Number(b.kind === preferredKind) - Number(a.kind === preferredKind);
      if (kindOrder !== 0) return kindOrder;
      const at = a.created_at ? Date.parse(a.created_at) : 0;
      const bt = b.created_at ? Date.parse(b.created_at) : 0;
      return bt - at;
    })
    .map((item) => apiClient.entities.galleryCropUrl(item.entity_id, item.id));

  const thumbnailSources = entityDetail
    ? [
        entityDetail.recent_events?.[0]?.thumbnail_url,
        entityDetail.thumbnail_path,
        ...galleryUrls,
      ]
    : [];

  const labelSource = entityDetail ?? entity;
  const displayName = labelSource ? getEntityDisplayName(labelSource) : 'Unknown entity';
  const isNamed = labelSource ? entityHasResolvedLabel(labelSource) : false;

  return (
    <Dialog open={open} onOpenChange={(isOpen) => !isOpen && onClose()}>
      <DialogContent className="max-w-2xl max-h-[90vh] flex flex-col">
        <DialogHeader className="flex-shrink-0">
          <div className="flex items-center justify-between">
            <DialogTitle className="flex items-center gap-2">
              {entity && getEntityTypeIcon(entity.entity_type)}
              <span className={cn(!isNamed && 'text-muted-foreground italic')}>
                {displayName}
              </span>
            </DialogTitle>
            {/* P16-3.4: Edit button in header (AC1, AC4) */}
            {entityDetail && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-8 w-8"
                    onClick={() => setIsEditModalOpen(true)}
                    aria-label={`Edit ${displayName}`}
                  >
                    <Pencil className="h-4 w-4" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent>
                  <p>Edit entity</p>
                </TooltipContent>
              </Tooltip>
            )}
          </div>
        </DialogHeader>

        {isLoading && (
          <div className="space-y-4 p-4">
            <Skeleton className="w-full h-48" />
            <Skeleton className="h-4 w-3/4" />
            <Skeleton className="h-4 w-1/2" />
            <div className="space-y-2 mt-4">
              {Array.from({ length: 3 }).map((_, i) => (
                <Skeleton key={i} className="h-20 w-full" />
              ))}
            </div>
          </div>
        )}

        {!isLoading && entityDetail && (
          <div className="flex-1 overflow-hidden flex flex-col">
            {/* Main entity info */}
            <div className="flex-shrink-0 space-y-4 pb-4 border-b">
              {/* Thumbnail and basic info row */}
              <div className="flex gap-4">
                {/* Thumbnail */}
                <div className="w-32 h-32 flex-shrink-0 bg-muted rounded-lg overflow-hidden">
                  <EntityThumbnail
                    key={entityDetail.id}
                    entityType={entityDetail.entity_type}
                    sources={thumbnailSources}
                    alt={displayName}
                  />
                </div>

                {/* Info */}
                <div className="flex-1 space-y-2">
                  {/* Name editing */}
                  <EntityNameEdit
                    entityId={entityDetail.id}
                    currentName={entityDetail.name}
                    fallbackLabel={getEntityDisplayName(entityDetail)}
                    fallbackIsGeneric={!entityHasResolvedLabel(entityDetail)}
                  />

                  {/* Type badge */}
                  <div>
                    <Badge variant="secondary" className="gap-1 capitalize">
                      {getEntityTypeIcon(entityDetail.entity_type)}
                      {entityDetail.entity_type}
                    </Badge>
                  </div>

                  {/* Stats */}
                  <div className="text-sm text-muted-foreground space-y-1">
                    <p>
                      <span className="font-medium">{entityDetail.occurrence_count}</span>{' '}
                      occurrence{entityDetail.occurrence_count !== 1 ? 's' : ''}
                    </p>
                    <p>
                      First seen:{' '}
                      {parseApiDate(entityDetail.first_seen_at)!.toLocaleDateString()}
                    </p>
                    <p>
                      Last seen:{' '}
                      {formatDistanceToNow(parseApiDate(entityDetail.last_seen_at)!, {
                        addSuffix: true,
                      })}
                    </p>
                  </div>
                </div>
              </div>

              {/* Delete button */}
              <div className="flex justify-end">
                <Button
                  variant="destructive"
                  size="sm"
                  onClick={() => entity && onDelete(entity)}
                >
                  <Trash2 className="h-4 w-4 mr-2" />
                  Delete Entity
                </Button>
              </div>
            </div>

            {/* Reference gallery: face upload for people, crops for people and vehicles */}
            <EntityGallerySection
              entityId={entityDetail.id}
              entityType={entityDetail.entity_type}
            />

            {/* Tabs for Events and Alert Rules (Story P9-4.2, P10-1.5, P12-1.5) */}
            <div className="flex-1 pt-4 flex flex-col min-h-0">
              <Tabs defaultValue="events" className="flex flex-col flex-1 min-h-0">
                <TabsList className="flex-shrink-0 w-full grid grid-cols-2">
                  <TabsTrigger value="events">
                    {linkedEventCount !== null ? `Events (${linkedEventCount})` : 'Events'}
                  </TabsTrigger>
                  <TabsTrigger value="alerts">
                    Alert Rules
                  </TabsTrigger>
                </TabsList>
                <TabsContent value="events" className="flex-1 min-h-0 overflow-hidden mt-3">
                  <EntityEventList
                    entityId={entityDetail.id}
                    occurrenceCount={entityDetail.occurrence_count}
                    onEventClick={handleEventClick}
                  />
                </TabsContent>
                <TabsContent value="alerts" className="flex-1 min-h-0 overflow-auto mt-3">
                  <EntityAlertRules entityId={entityDetail.id} />
                </TabsContent>
              </Tabs>
            </div>
          </div>
        )}
      </DialogContent>

      {/* P15-1.3: Nested Event Detail Modal */}
      <EventDetailModal
        event={selectedEvent}
        open={isEventDetailOpen}
        onClose={handleEventDetailClose}
      />

      {/* P16-3.4: Entity Edit Modal (AC2, AC3) */}
      {entityDetail && (
        <EntityEditModal
          open={isEditModalOpen}
          onOpenChange={setIsEditModalOpen}
          entity={{
            id: entityDetail.id,
            entity_type: entityDetail.entity_type,
            name: entityDetail.name,
            notes: entityDetail.notes,
            is_vip: entityDetail.is_vip,
            is_blocked: entityDetail.is_blocked,
            thumbnail_path: entityDetail.thumbnail_path,
          } as EntityEditData}
        />
      )}
    </Dialog>
  );
}
