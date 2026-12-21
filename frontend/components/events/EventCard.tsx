/**
 * EventCard component - displays individual event in timeline
 */

'use client';

import { useState, memo } from 'react';
import { formatDistanceToNow } from 'date-fns';
import { Video, ChevronDown, ChevronUp, Images } from 'lucide-react';
import type { IEvent, SmartDetectionType } from '@/types/event';
import { Card } from '@/components/ui/card';
import { SourceTypeBadge } from './SourceTypeBadge';
import { SmartDetectionBadge } from './SmartDetectionBadge';
import { CorrelationIndicator } from './CorrelationIndicator';
import { AnalysisModeBadge } from './AnalysisModeBadge';
import { AIProviderBadge } from './AIProviderBadge';
import { ConfidenceIndicator } from './ConfidenceIndicator';
import { ReAnalyzeButton } from './ReAnalyzeButton';
import { ReanalyzedIndicator } from './ReanalyzedIndicator';
import { FeedbackButtons } from './FeedbackButtons';
import { AnomalyBadge } from './AnomalyBadge';
import { FrameGalleryModal } from './FrameGalleryModal';
import { VideoPlayerModal } from '@/components/video/VideoPlayerModal';
import { EventEntities } from './EventEntities';
import { LikelyVehicleGuess } from './LikelyVehicleGuess';
import { cn } from '@/lib/utils';
import { parseApiDate } from '@/lib/datetime';
import { readIncident } from '@/lib/incident';

interface EventCardProps {
  event: IEvent;
  onClick: () => void;
  /** Story P2-4.4: Callback when a correlated event camera is clicked */
  onCorrelatedEventClick?: (eventId: string) => void;
  /** Story P2-4.4: Whether this card is currently highlighted (from correlation scroll) */
  isHighlighted?: boolean;
  /** Story P3-6.4: Callback when event is re-analyzed */
  onReanalyze?: (updatedEvent: IEvent) => void;
  /** Elevate thumbnail fetch priority for above-the-fold LCP candidates */
  priority?: boolean;
}

const OBJECT_ICONS: Record<string, string> = {
  person: '👤',
  vehicle: '🚗',
  animal: '🐾',
  package: '📦',
  unknown: '❓',
};

export const EventCard = memo(function EventCard({
  event,
  onClick,
  onCorrelatedEventClick,
  isHighlighted = false,
  onReanalyze,
  priority = false,
}: EventCardProps) {
  const [isExpanded, setIsExpanded] = useState(false);
  // #720: per-camera description stays reachable under a combined one
  const [showCameraDescription, setShowCameraDescription] = useState(false);
  const [imageError, setImageError] = useState(false);
  // Story P8-2.2: Frame gallery modal state
  const [frameGalleryOpen, setFrameGalleryOpen] = useState(false);
  // Story P8-3.2: Video player modal state
  const [videoPlayerOpen, setVideoPlayerOpen] = useState(false);

  // Story P2-4.4: Check if event has correlations
  const hasCorrelations = event.correlated_events && event.correlated_events.length > 0;

  const eventDate = parseApiDate(event.timestamp)!;
  const relativeTime = formatDistanceToNow(eventDate, {
    addSuffix: true,
  });

  // Determine thumbnail source
  // thumbnail_path from DB is already full API path like "/api/v1/thumbnails/2025-11-25/uuid.jpg"
  const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? '';
  const thumbnailSrc = event.thumbnail_base64
    ? `data:image/jpeg;base64,${event.thumbnail_base64}`
    : event.thumbnail_path
    ? `${apiUrl}${event.thumbnail_path}`
    : null;


  // Truncate description to 3 lines (~150 chars)
  // #720: a grouped incident with a finished combined pass shows that text;
  // otherwise (no group, pending, fallback, failed) the per-camera text.
  const incident = event.correlation_group_id ? readIncident(event) : null;
  const combinedDescription = incident?.combinedDescription ?? null;
  const incidentEntityCount = incident?.matchedEntityIds.length ?? 0;
  const primaryText = combinedDescription ?? event.description;
  const MAX_LENGTH = 150;
  const isTruncated = primaryText.length > MAX_LENGTH;
  const displayDescription = !isExpanded && isTruncated
    ? primaryText.slice(0, MAX_LENGTH) + '...'
    : primaryText;

  return (
    <Card
      className={cn(
        "overflow-hidden cursor-pointer transition-all hover:shadow-md hover:border-blue-300 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2",
        // Story P2-4.4: Visual grouping for correlated events (AC4)
        hasCorrelations && "border-l-4 border-l-blue-400",
        // Story P2-4.4: Highlight animation when scrolled to from correlation link (AC3)
        isHighlighted && "ring-2 ring-blue-500 ring-offset-2 animate-pulse"
      )}
      role="button"
      tabIndex={0}
      aria-label={`View details for ${event.camera_name || 'camera'} event`}
      onClick={onClick}
      onKeyDown={(e) => {
        if (e.target === e.currentTarget && (e.key === 'Enter' || e.key === ' ')) {
          e.preventDefault();
          onClick();
        }
      }}
      data-event-id={event.id}
    >
      <div className="flex flex-col sm:flex-row">
        {/* Thumbnail - Story P8-2.2: Clickable to open frame gallery */}
        <button
          type="button"
          className="relative w-full sm:w-80 h-48 bg-gray-100 flex-shrink-0 group cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-purple-500 focus-visible:ring-offset-2"
          onClick={(e) => {
            e.stopPropagation();
            setFrameGalleryOpen(true);
          }}
          aria-label="View analysis frames"
        >
          {thumbnailSrc && !imageError ? (
            <>
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img
                key={thumbnailSrc}
                src={thumbnailSrc}
                alt="Event thumbnail"
                width={320}
                height={192}
                loading={priority ? undefined : 'lazy'}
                fetchPriority={priority ? 'high' : undefined}
                decoding="async"
                className="w-full h-full object-cover transition-transform group-hover:scale-[1.02]"
                onError={() => setImageError(true)}
              />
              {/* Hover overlay to indicate clickability */}
              <div className="absolute inset-0 bg-black/0 group-hover:bg-black/20 transition-colors flex items-center justify-center">
                <div className="opacity-0 group-hover:opacity-100 transition-opacity bg-black/60 rounded-full p-3">
                  <Images className="w-6 h-6 text-white" />
                </div>
              </div>
            </>
          ) : (
            <div className="absolute inset-0 flex items-center justify-center bg-gray-200">
              <Video className="w-12 h-12 text-gray-400" />
              <span className="sr-only">No thumbnail available</span>
            </div>
          )}
        </button>

        {/* Event Details */}
        <div className="flex-1 p-4 space-y-3">
          {/* Timestamp, Camera, and Source Type */}
          <div className="flex items-center justify-between text-sm text-muted-foreground">
            <div className="flex items-center space-x-2">
              <Video className="w-4 h-4" />
              <span>{event.camera_name || `Camera ${event.camera_id.slice(0, 8)}`}</span>
            </div>
            <div className="flex items-center gap-2">
              <time
                dateTime={event.timestamp}
                title={eventDate.toLocaleString()}
                className="font-medium"
              >
                {relativeTime}
              </time>
              {/* Story P3-3.4: Analysis Mode Badge (AC1, AC2, AC3, AC4) */}
              <AnalysisModeBadge
                analysisMode={event.analysis_mode}
                frameCountUsed={event.frame_count_used}
                fallbackReason={event.fallback_reason}
              />
              {/* Story P3-4.5: AI Provider Badge */}
              <AIProviderBadge provider={event.provider_used} />
              {/* Story P3-6.3: AI Confidence Indicator (AC1, AC2, AC3, AC4, AC5, AC6) */}
              <ConfidenceIndicator
                aiConfidence={event.ai_confidence}
                lowConfidence={event.low_confidence}
                vagueReason={event.vague_reason}
              />
              {/* Story P3-6.4: Re-analyzed Indicator (AC7) */}
              <ReanalyzedIndicator reanalyzedAt={event.reanalyzed_at} />
              {/* Story P3-6.4: Re-analyze Button for low confidence events (AC1) */}
              <ReAnalyzeButton
                event={event}
                onReanalyze={onReanalyze}
              />
              {/* Story P4-7.3: Anomaly Badge (AC1) */}
              <AnomalyBadge score={event.anomaly_score} />
              {/* Story P8-3.2: Video indicator (AC2.6, AC2.7) */}
              {event.video_path && (
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    setVideoPlayerOpen(true);
                  }}
                  className="p-1 rounded hover:bg-gray-100 transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 focus-visible:ring-offset-1"
                  aria-label="Play motion video"
                  title="Watch motion video"
                >
                  <Video className="w-4 h-4 text-blue-600" />
                </button>
              )}
              {event.source_type && (
                <SourceTypeBadge sourceType={event.source_type} />
              )}
            </div>
          </div>

          {/* Description */}
          <div className="space-y-1">
            {combinedDescription && (
              <p className="text-xs font-medium text-blue-700" data-testid="incident-summary-label">
                Incident summary (all cameras)
              </p>
            )}
            <p className="text-sm leading-relaxed">{displayDescription}</p>
            {isTruncated && (
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  setIsExpanded(!isExpanded);
                }}
                className="text-xs text-blue-600 hover:text-blue-700 font-medium flex items-center rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 focus-visible:ring-offset-1"
                aria-expanded={isExpanded}
                aria-label={isExpanded ? 'Show less of description' : 'Read more of description'}
              >
                {isExpanded ? (
                  <>
                    Show less <ChevronUp className="w-3 h-3 ml-1" />
                  </>
                ) : (
                  <>
                    Read more <ChevronDown className="w-3 h-3 ml-1" />
                  </>
                )}
              </button>
            )}
            {combinedDescription && (
              <>
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    setShowCameraDescription(!showCameraDescription);
                  }}
                  className="text-xs text-blue-600 hover:text-blue-700 font-medium rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 focus-visible:ring-offset-1"
                  aria-expanded={showCameraDescription}
                >
                  {showCameraDescription ? 'Hide this camera\'s description' : 'Show this camera\'s description'}
                </button>
                {showCameraDescription && (
                  <p className="text-sm leading-relaxed text-muted-foreground" data-testid="camera-description">
                    {event.description}
                  </p>
                )}
              </>
            )}
            {incidentEntityCount > 0 && (
              <span
                className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-blue-50 text-blue-700"
                data-testid="incident-entity-count"
              >
                {incidentEntityCount} identified across cameras
              </span>
            )}
          </div>

          {/* Detected Objects */}
          <div className="flex flex-wrap gap-1.5">
            {/* Smart Detection Badge for Protect events */}
            {event.smart_detection_type && (
              <SmartDetectionBadge
                detectionType={event.smart_detection_type as SmartDetectionType}
              />
            )}
            {event.objects_detected.map((obj, idx) => (
              <span
                key={idx}
                className="inline-flex items-center px-2 py-1 rounded-full text-xs font-medium bg-gray-100 text-gray-700"
              >
                <span className="mr-1">{OBJECT_ICONS[obj] || OBJECT_ICONS.unknown}</span>
                {obj.charAt(0).toUpperCase() + obj.slice(1)}
              </span>
            ))}
          </div>

          {/* Story P2-4.4: Correlation Indicator (AC1, AC2, AC3, AC8) */}
          {hasCorrelations && onCorrelatedEventClick && (
            <CorrelationIndicator
              correlatedEvents={event.correlated_events!}
              onEventClick={onCorrelatedEventClick}
            />
          )}

          {/* Story P9-4.4 / P16-4.3 / issue #652: entity chips, add, re-classify */}
          <div className="flex items-center justify-between gap-2 mt-2">
            {/* Issue #652: one chip per entity, each removable; Add keeps the others */}
            <div className="flex flex-wrap items-center gap-2">
              <EventEntities event={event} onReanalyze={onReanalyze} />
              <LikelyVehicleGuess event={event} />
            </div>

            {/* Story P4-5.1: Feedback Buttons (AC1, AC2, AC8, AC9, AC10) */}
            {/* Story P9-3.3: Pass smart_detection_type for package feedback */}
            <FeedbackButtons
              eventId={event.id}
              existingFeedback={event.feedback}
              smartDetectionType={event.smart_detection_type}
            />
          </div>
        </div>
      </div>

      {/* Story P8-2.2: Frame Gallery Modal (AC2.1 - AC2.8) */}
      <FrameGalleryModal
        eventId={event.id}
        open={frameGalleryOpen}
        onOpenChange={setFrameGalleryOpen}
      />

      {/* Story P8-3.2: Video Player Modal (AC2.7, AC2.8, AC2.9) */}
      <VideoPlayerModal
        open={videoPlayerOpen}
        onOpenChange={setVideoPlayerOpen}
        eventId={event.id}
        cameraName={event.camera_name}
        timestamp={event.timestamp}
      />
    </Card>
  );
});
