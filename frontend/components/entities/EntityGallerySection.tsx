/**
 * EntityGallerySection - reference gallery manager on the entity detail view.
 *
 * Shows the face (person) or vehicle crops an entity is matched against.
 * Operators and admins can upload a face photo for a person and remove single
 * crops; admins can reset the whole gallery after confirming.
 */

'use client';

import { useId, useRef, useState, type DragEvent } from 'react';
import { Images, Loader2, Trash2, Upload } from 'lucide-react';
import { toast } from 'sonner';

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { useAuth } from '@/contexts/AuthContext';
import {
  isApiError,
  useDeleteGalleryItem,
  useEntityGallery,
  useResetEntityGallery,
  useUploadGalleryPhoto,
} from '@/hooks/useEntities';
import { apiClient, type IEntityGalleryItem } from '@/lib/api-client';
import { parseApiDate } from '@/lib/datetime';
import { cn } from '@/lib/utils';

export const MAX_FACE_PHOTO_BYTES = 10 * 1024 * 1024;
const ACCEPTED_TYPES = ['image/jpeg', 'image/png', 'image/webp'];
const ACCEPTED_EXTENSIONS = /\.(jpe?g|png|webp)$/i;

interface EntityGallerySectionProps {
  entityId: string;
  entityType: string;
}

function errorMessage(error: unknown, fallback: string): string {
  if (isApiError(error) && error.message) return error.message;
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}

function formatEnrolled(value: string | null | undefined): string {
  const date = value ? parseApiDate(value) : null;
  return date ? date.toLocaleDateString() : 'Unknown date';
}

function sourceLabel(item: IEntityGalleryItem): string {
  if (item.source_event_id) return 'From event';
  // Uploaded photos have no source event. An event-sourced crop whose event
  // was deleted also loses its source id, so only call it uploaded for faces
  // when there is no observation either.
  if (!item.source_observation_id && item.kind === 'face') return 'Uploaded photo';
  return 'Saved reference';
}

/** Client-side check before upload; the server validates the real content. */
export function validateFacePhoto(file: File): string | null {
  const typeOk = ACCEPTED_TYPES.includes(file.type) || (!file.type && ACCEPTED_EXTENSIONS.test(file.name));
  if (!typeOk) return 'Choose a JPEG, PNG, or WebP photo.';
  if (file.size > MAX_FACE_PHOTO_BYTES) return 'That photo is larger than 10 MB. Choose a smaller photo.';
  if (file.size === 0) return 'That file is empty. Choose a JPEG, PNG, or WebP photo.';
  return null;
}

export function EntityGallerySection({ entityId, entityType }: EntityGallerySectionProps) {
  const isPerson = entityType === 'person';
  const isVehicle = entityType === 'vehicle';
  const supported = isPerson || isVehicle;

  const { isAdmin, isOperator } = useAuth();
  const canEdit = isAdmin || isOperator;

  const inputId = useId();
  const tipId = useId();
  const errorId = useId();
  const inputRef = useRef<HTMLInputElement>(null);

  const gallery = useEntityGallery(entityId, supported);
  const upload = useUploadGalleryPhoto(entityId);
  const removeItem = useDeleteGalleryItem(entityId);
  const reset = useResetEntityGallery(entityId);

  const [uploadError, setUploadError] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const [confirmReset, setConfirmReset] = useState(false);
  const [removingId, setRemovingId] = useState<string | null>(null);

  if (!supported) return null;

  const items = gallery.data?.items ?? [];
  // Vehicles only show the section when they have reference crops.
  if (isVehicle && !gallery.isLoading && items.length === 0) return null;

  const handleFile = async (file: File | undefined) => {
    if (!file || upload.isPending) return;
    const problem = validateFacePhoto(file);
    if (problem) {
      setUploadError(problem);
      toast.error('Could not upload photo', { description: problem });
      return;
    }
    setUploadError(null);
    try {
      const result = await upload.mutateAsync(file);
      if (result.status === 'already_enrolled') {
        toast.info('That photo is already in this gallery');
      } else {
        toast.success('Face photo added to the reference gallery');
      }
    } catch (error) {
      const message = errorMessage(error, 'Could not upload photo');
      setUploadError(message);
      toast.error('Could not upload photo', { description: message });
    } finally {
      if (inputRef.current) inputRef.current.value = '';
    }
  };

  const onDrop = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragging(false);
    if (!canEdit || upload.isPending) return;
    void handleFile(event.dataTransfer.files?.[0]);
  };

  const handleRemove = async (item: IEntityGalleryItem) => {
    setRemovingId(item.id);
    try {
      await removeItem.mutateAsync(item.id);
      toast.success('Reference crop removed');
    } catch (error) {
      toast.error('Could not remove crop', { description: errorMessage(error, 'Try again') });
    } finally {
      setRemovingId(null);
    }
  };

  const handleReset = async () => {
    try {
      const result = await reset.mutateAsync();
      toast.success(`Gallery reset (${result.deleted_count} removed)`);
      setConfirmReset(false);
    } catch (error) {
      toast.error('Could not reset gallery', { description: errorMessage(error, 'Try again') });
    }
  };

  const title = isPerson ? 'Reference gallery' : 'Vehicle reference gallery';

  return (
    <section
      className="flex-shrink-0 space-y-3 border-b py-4"
      aria-labelledby={`${inputId}-heading`}
      data-testid="entity-gallery-section"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 id={`${inputId}-heading`} className="flex items-center gap-2 text-sm font-semibold">
          <Images className="h-4 w-4" aria-hidden="true" />
          {title}
          {!gallery.isLoading && (
            <span className="font-normal text-muted-foreground">({items.length})</span>
          )}
        </h3>
        {isAdmin && items.length > 0 && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => setConfirmReset(true)}
            disabled={reset.isPending}
          >
            Reset gallery
          </Button>
        )}
      </div>

      {gallery.isLoading ? (
        <div className="flex gap-3" data-testid="entity-gallery-loading" aria-busy="true">
          {Array.from({ length: 3 }).map((_, i) => (
            <Skeleton key={i} className="h-24 w-24 rounded-md" />
          ))}
        </div>
      ) : gallery.isError ? (
        <p className="text-sm text-destructive" role="alert">
          Could not load the reference gallery.
        </p>
      ) : items.length === 0 ? (
        <p className="text-sm text-muted-foreground" data-testid="entity-gallery-empty">
          No reference crops yet. Upload a face photo to start recognising this person.
        </p>
      ) : (
        <ul className="grid grid-cols-3 gap-3 sm:grid-cols-4 md:grid-cols-5" aria-label="Reference crops">
          {items.map((item, index) => {
            const label = sourceLabel(item);
            const enrolled = formatEnrolled(item.created_at);
            return (
              <li key={item.id} className="space-y-1" data-testid="entity-gallery-item">
                <div className="relative aspect-square overflow-hidden rounded-md border bg-muted">
                  {item.has_crop ? (
                    // eslint-disable-next-line @next/next/no-img-element
                    <img
                      src={apiClient.entities.galleryCropUrl(entityId, item.id)}
                      alt={`Reference crop ${index + 1}: ${label}, enrolled ${enrolled}`}
                      loading="lazy"
                      decoding="async"
                      className="h-full w-full object-cover"
                    />
                  ) : (
                    <div className="flex h-full w-full items-center justify-center text-xs text-muted-foreground">
                      No image
                    </div>
                  )}
                  {canEdit && (
                    <Button
                      type="button"
                      variant="destructive"
                      size="icon"
                      className="absolute right-1 top-1 h-7 w-7"
                      onClick={() => void handleRemove(item)}
                      disabled={removingId !== null}
                      aria-label={`Remove reference crop ${index + 1} (${label}, ${enrolled})`}
                    >
                      {removingId === item.id ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />
                      ) : (
                        <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                      )}
                    </Button>
                  )}
                </div>
                <p className="text-xs font-medium">{label}</p>
                <p className="text-xs text-muted-foreground">{enrolled}</p>
              </li>
            );
          })}
        </ul>
      )}

      {isPerson && canEdit && (
        <div
          className={cn(
            'rounded-lg border border-dashed p-3 transition-colors motion-reduce:transition-none',
            dragging && 'border-primary bg-primary/5'
          )}
          onDragOver={(e) => {
            e.preventDefault();
            if (!upload.isPending) setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={onDrop}
          data-testid="entity-gallery-dropzone"
        >
          <div className="flex flex-wrap items-center gap-3">
            <input
              ref={inputRef}
              id={inputId}
              type="file"
              name="face-photo"
              accept="image/jpeg,image/png,image/webp,.jpg,.jpeg,.png,.webp"
              className="sr-only"
              disabled={upload.isPending}
              tabIndex={-1}
              aria-describedby={uploadError ? `${tipId} ${errorId}` : tipId}
              aria-invalid={uploadError ? true : undefined}
              onChange={(e) => void handleFile(e.target.files?.[0])}
            />
            <Button
              type="button"
              size="sm"
              variant="secondary"
              onClick={() => inputRef.current?.click()}
              disabled={upload.isPending}
              aria-controls={inputId}
            >
              {upload.isPending ? (
                <Loader2 className="mr-2 h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
              ) : (
                <Upload className="mr-2 h-4 w-4" aria-hidden="true" />
              )}
              {upload.isPending ? 'Uploading…' : 'Upload face photo'}
            </Button>
            <label htmlFor={inputId} className="sr-only">
              Upload face photo
            </label>
            <span className="text-xs text-muted-foreground">or drag and drop a photo here</span>
          </div>
          <p id={tipId} className="mt-2 text-xs text-muted-foreground">
            Use a clear, front-facing photo of one person. 3–5 angles work best.
          </p>
          {upload.isPending && (
            <p className="mt-2 text-xs text-muted-foreground" role="status">
              Checking the photo for a face…
            </p>
          )}
          {uploadError && (
            <p id={errorId} className="mt-2 text-sm text-destructive" role="alert">
              {uploadError}
            </p>
          )}
        </div>
      )}

      <AlertDialog open={confirmReset} onOpenChange={setConfirmReset}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Reset reference gallery?</AlertDialogTitle>
            <AlertDialogDescription>
              This removes all {items.length} reference crop{items.length === 1 ? '' : 's'} for this{' '}
              {isPerson ? 'person' : 'vehicle'}. Recognition will not match it again until new
              references are added. This cannot be undone.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={reset.isPending}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              onClick={(e) => {
                e.preventDefault();
                void handleReset();
              }}
              disabled={reset.isPending}
            >
              {reset.isPending ? 'Resetting…' : 'Reset gallery'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </section>
  );
}
