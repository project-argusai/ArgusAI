/**
 * Per-camera Protect stream status and overrides (#691 Phase 3 PR4).
 *
 * - Live status from GET /api/v1/cameras/{id}/stream-status (polled only
 *   while PROTECT_STREAM_ENABLED is on).
 * - The camera's partial `stream_config` override, showing each effective
 *   value with whether it is overridden here or inherited from the system
 *   setting / .env default. Admins can override single fields or reset the
 *   camera to inherit everything. Saves apply without restarting capture.
 */

'use client';

import { useMemo } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Info, Loader2, Radio } from 'lucide-react';
import { toast } from 'sonner';

import { StreamFieldControl } from '@/components/settings/StreamFieldControl';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Label } from '@/components/ui/label';
import { useAuth } from '@/contexts/AuthContext';
import { useResettableState } from '@/hooks/useResettableState';
import { apiClient } from '@/lib/api-client';
import { CSRF_ORIGIN_DENIED_MESSAGE, isCsrfOriginDenied } from '@/lib/csrf-error';
import {
  STREAM_FIELDS,
  buildCameraStreamConfigPayload,
  describeSource,
  draftFromCameraConfig,
  draftsEqual,
  formatStreamValue,
  validateDraft,
  type StreamDraft,
  type StreamDraftValue,
} from '@/lib/stream-config';
import type { ICamera } from '@/types/camera';
import type { CameraStreamConfig, EditableStreamField } from '@/types/stream-config';
import { StreamStatusPanel } from './StreamStatusPanel';

/** Live status refresh interval while streaming is enabled. */
export const STREAM_STATUS_REFRESH_MS = 10_000;
const INHERIT_LABEL = 'Inherit default';

export function streamStatusQueryKey(cameraId: string) {
  return ['cameras', cameraId, 'stream-status'];
}

interface CameraStreamSettingsProps {
  camera: ICamera;
  className?: string;
}

export function CameraStreamSettings({ camera, className }: CameraStreamSettingsProps) {
  const { isAdmin } = useAuth();
  const queryClient = useQueryClient();
  const statusKey = streamStatusQueryKey(camera.id);

  const statusQuery = useQuery({
    queryKey: statusKey,
    queryFn: () => apiClient.cameras.getStreamStatus(camera.id),
    refetchInterval: (query) =>
      query.state.data?.effective_config?.enabled ? STREAM_STATUS_REFRESH_MS : false,
  });

  const [savedConfig, setSavedConfig] = useResettableState<CameraStreamConfig | null>(
    camera.stream_config ?? null
  );
  const initialDraft = useMemo(() => draftFromCameraConfig(savedConfig), [savedConfig]);
  const [draft, setDraft] = useResettableState<StreamDraft>(initialDraft);

  const errors = validateDraft(draft);
  const hasErrors = Object.keys(errors).length > 0;
  const isDirty = !draftsEqual(draft, initialDraft);
  const readOnly = !isAdmin;

  const mutation = useMutation({
    mutationFn: async (streamConfig: CameraStreamConfig | null): Promise<CameraStreamConfig | null> => {
      if (camera.protect_controller_id && camera.protect_camera_id) {
        const data = await apiClient.protect.updateCameraStreamConfig(
          camera.protect_controller_id,
          camera.protect_camera_id,
          streamConfig
        );
        return data.stream_config ?? null;
      }
      const updated = await apiClient.cameras.update(camera.id, { stream_config: streamConfig });
      return updated.stream_config ?? null;
    },
    onSuccess: (stored) => {
      setSavedConfig(stored);
      queryClient.invalidateQueries({ queryKey: statusKey });
      toast.success(stored ? 'Stream overrides saved' : 'Camera now inherits all stream defaults');
    },
    onError: (error: Error) => {
      toast.error(isCsrfOriginDenied(error) ? CSRF_ORIGIN_DENIED_MESSAGE : error.message || 'Failed to save stream overrides');
    },
  });

  const setField = (field: EditableStreamField, value: StreamDraftValue) => {
    setDraft((prev) => ({ ...prev, [field]: value }));
  };

  const resetToInherited = () => {
    const cleared = {} as StreamDraft;
    for (const meta of STREAM_FIELDS) cleared[meta.field] = null;
    setDraft(cleared);
  };

  const save = () => {
    if (hasErrors || readOnly) return;
    mutation.mutate(buildCameraStreamConfigPayload(draft, savedConfig));
  };

  const status = statusQuery.data;
  const resolved = status?.effective_config;
  const isSaving = mutation.isPending;
  const hasAnyOverride = STREAM_FIELDS.some((meta) => draft[meta.field] !== null);

  return (
    <Card className={className}>
      <CardHeader>
        <div className="flex items-center gap-2">
          <Radio className="h-5 w-5 text-cyan-500" />
          <CardTitle>Protect Stream</CardTitle>
          {resolved && (
            <Badge variant={resolved.inherited ? 'outline' : 'default'} data-testid="stream-config-inherited">
              {resolved.inherited ? 'All inherited' : 'Has overrides'}
            </Badge>
          )}
        </div>
        <CardDescription>
          Live stream status and per-camera overrides of the global Protect stream defaults.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-6">
        <section aria-labelledby={`stream-status-heading-${camera.id}`} className="space-y-2">
          <h3 id={`stream-status-heading-${camera.id}`} className="text-sm font-semibold">
            Live status
          </h3>
          {statusQuery.isLoading ? (
            <div className="flex items-center gap-2 text-sm text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" />
              Loading stream status…
            </div>
          ) : status ? (
            <StreamStatusPanel status={status} />
          ) : (
            <p className="text-sm text-muted-foreground" data-testid="stream-status-unavailable">
              Stream status is unavailable right now.
            </p>
          )}
        </section>

        <section aria-labelledby={`stream-overrides-heading-${camera.id}`} className="space-y-4">
          <div>
            <h3 id={`stream-overrides-heading-${camera.id}`} className="text-sm font-semibold">
              Stream overrides
            </h3>
            <p className="text-xs text-muted-foreground">
              Fields left on &quot;{INHERIT_LABEL}&quot; use the system setting or the server&apos;s .env default.
            </p>
          </div>

          <div className="flex gap-2 p-3 rounded-lg bg-muted text-xs text-muted-foreground">
            <Info className="h-4 w-4 shrink-0 mt-0.5" />
            <p>Changes apply without restarting capture.</p>
          </div>

          {readOnly && (
            <p className="text-xs text-muted-foreground" data-testid="stream-config-read-only">
              Only administrators can change stream overrides.
            </p>
          )}

          <div className="space-y-5">
            {STREAM_FIELDS.map((meta) => {
              const id = `camera-stream-${meta.field}`;
              const overridden = draft[meta.field] !== null;
              const source = resolved?.sources?.[meta.field];
              const effective = resolved ? (resolved[meta.field] as string | number | boolean) : null;
              const capped =
                meta.field === 'vlm_frames' &&
                source === 'camera' &&
                savedConfig?.vlm_frames != null &&
                resolved != null &&
                resolved.vlm_frames < savedConfig.vlm_frames;
              return (
                <div key={meta.field} className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-start">
                  <div className="space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <Label htmlFor={id}>{meta.label}</Label>
                      <Badge variant={overridden ? 'default' : 'outline'} data-testid={`${id}-state`}>
                        {overridden ? 'Overridden' : 'Inherited'}
                      </Badge>
                    </div>
                    {resolved && (
                      <p className="text-xs text-muted-foreground" data-testid={`${id}-effective`}>
                        Effective: {formatStreamValue(meta, effective)} · {describeSource(source)}
                      </p>
                    )}
                    {capped && (
                      <p className="text-xs text-amber-600 dark:text-amber-400">
                        Capped at the server&apos;s local VLM frame limit.
                      </p>
                    )}
                  </div>
                  <StreamFieldControl
                    id={id}
                    meta={meta}
                    value={draft[meta.field]}
                    onChange={(value) => setField(meta.field, value)}
                    inheritLabel={INHERIT_LABEL}
                    disabled={readOnly || isSaving}
                    error={errors[meta.field]}
                    ariaLabel={`${meta.label} override`}
                  />
                </div>
              );
            })}
          </div>

          {!readOnly && (
            <div className="flex justify-between pt-4 border-t">
              <div className="flex gap-2">
                <Button
                  type="button"
                  variant="outline"
                  onClick={resetToInherited}
                  disabled={isSaving || !hasAnyOverride}
                >
                  Reset to inherited
                </Button>
                {isDirty && (
                  <Button type="button" variant="ghost" onClick={() => setDraft(initialDraft)} disabled={isSaving}>
                    Cancel
                  </Button>
                )}
              </div>
              <Button type="button" onClick={save} disabled={!isDirty || hasErrors || isSaving}>
                {isSaving && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
                Save overrides
              </Button>
            </div>
          )}
        </section>
      </CardContent>
    </Card>
  );
}
