/**
 * Global Protect Stream Defaults (#691 Phase 3 PR4).
 *
 * Admin overrides of the 7 runtime-overridable Protect stream defaults. Each
 * field is either overridden or "not set", in which case the server's .env
 * default applies. Saving sends only changed fields to PUT /system/settings;
 * a field reset to its .env default is sent as an explicit `null`, which
 * deletes the stored override. Cameras can override these again individually.
 */

'use client';

import { useMemo } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Info, Loader2, Radio } from 'lucide-react';
import { toast } from 'sonner';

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
  buildSystemStreamPayload,
  draftFromSystemSettings,
  draftsEqual,
  validateDraft,
  type StreamDraft,
  type StreamDraftValue,
} from '@/lib/stream-config';
import type { EditableStreamField, SystemStreamSettings } from '@/types/stream-config';
import { StreamFieldControl } from './StreamFieldControl';
import { UnsavedIndicator } from './UnsavedIndicator';

const SETTINGS_QUERY_KEY = ['settings'];
const INHERIT_LABEL = 'Use .env default';

function pickStreamSettings(data: Partial<SystemStreamSettings> | undefined): Partial<SystemStreamSettings> {
  const picked: Partial<SystemStreamSettings> = {};
  if (!data) return picked;
  for (const meta of STREAM_FIELDS) {
    (picked as Record<string, unknown>)[meta.systemKey] = data[meta.systemKey] ?? null;
  }
  return picked;
}

export function ProtectStreamSettings({ className }: { className?: string }) {
  const { isAdmin } = useAuth();
  const queryClient = useQueryClient();

  const settingsQuery = useQuery({
    queryKey: SETTINGS_QUERY_KEY,
    queryFn: () => apiClient.settings.get(),
    enabled: isAdmin,
  });

  const initial = useMemo(() => pickStreamSettings(settingsQuery.data), [settingsQuery.data]);
  const initialDraft = useMemo(() => draftFromSystemSettings(initial), [initial]);
  const [draft, setDraft] = useResettableState<StreamDraft>(initialDraft);

  const errors = validateDraft(draft);
  const hasErrors = Object.keys(errors).length > 0;
  const isDirty = !draftsEqual(draft, initialDraft);

  const mutation = useMutation({
    mutationFn: (payload: Partial<SystemStreamSettings>) => apiClient.settings.update(payload),
    onSuccess: (updated) => {
      queryClient.setQueryData(SETTINGS_QUERY_KEY, updated);
      queryClient.invalidateQueries({ queryKey: SETTINGS_QUERY_KEY });
      toast.success('Protect stream defaults saved');
    },
    onError: (error: Error) => {
      toast.error(isCsrfOriginDenied(error) ? CSRF_ORIGIN_DENIED_MESSAGE : error.message || 'Failed to save stream defaults');
    },
  });

  const setField = (field: EditableStreamField, value: StreamDraftValue) => {
    setDraft((prev) => ({ ...prev, [field]: value }));
  };

  const resetAllToEnv = () => {
    const cleared = {} as StreamDraft;
    for (const meta of STREAM_FIELDS) cleared[meta.field] = null;
    setDraft(cleared);
  };

  const save = () => {
    if (hasErrors) return;
    const payload = buildSystemStreamPayload(initial, draft);
    if (Object.keys(payload).length === 0) return;
    mutation.mutate(payload);
  };

  if (!isAdmin) {
    return (
      <Card className={className}>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Radio className="h-5 w-5 text-cyan-500" />
            <CardTitle>Protect Stream Defaults</CardTitle>
          </div>
          <CardDescription>Only administrators can view or change the global Protect stream defaults.</CardDescription>
        </CardHeader>
      </Card>
    );
  }

  if (settingsQuery.isLoading) {
    return (
      <Card className={className}>
        <CardContent className="flex items-center justify-center py-8">
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-label="Loading stream defaults" />
        </CardContent>
      </Card>
    );
  }

  if (settingsQuery.isError) {
    return (
      <Card className={className}>
        <CardHeader>
          <CardTitle>Protect Stream Defaults</CardTitle>
          <CardDescription className="text-destructive">Failed to load stream defaults.</CardDescription>
        </CardHeader>
      </Card>
    );
  }

  const isSaving = mutation.isPending;

  return (
    <Card className={className}>
      <CardHeader>
        <div className="flex items-center gap-2">
          <Radio className="h-5 w-5 text-cyan-500" />
          <CardTitle>Protect Stream Defaults</CardTitle>
          <UnsavedIndicator isDirty={isDirty} />
        </div>
        <CardDescription>
          Global defaults for direct Protect stream reading. Fields not set here use the server&apos;s
          .env default; each camera can override them again on its edit page.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-6">
        <div className="flex gap-2 p-3 rounded-lg bg-muted text-xs text-muted-foreground">
          <Info className="h-4 w-4 shrink-0 mt-0.5" />
          <p>
            Streaming only runs when the server&apos;s <code>PROTECT_STREAM_ENABLED</code> switch is on.
            Changes apply to running cameras without restarting capture.
          </p>
        </div>

        <div className="space-y-5">
          {STREAM_FIELDS.map((meta) => {
            const id = `protect-stream-${meta.field}`;
            const overridden = draft[meta.field] !== null;
            return (
              <div key={meta.field} className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-start">
                <div className="space-y-1">
                  <div className="flex items-center gap-2">
                    <Label htmlFor={id}>{meta.label}</Label>
                    <Badge
                      variant={overridden ? 'default' : 'outline'}
                      data-testid={`${id}-state`}
                    >
                      {overridden ? 'Overridden' : '.env default'}
                    </Badge>
                  </div>
                  <p className="text-xs text-muted-foreground">{meta.description}</p>
                </div>
                <StreamFieldControl
                  id={id}
                  meta={meta}
                  value={draft[meta.field]}
                  onChange={(value) => setField(meta.field, value)}
                  inheritLabel={INHERIT_LABEL}
                  disabled={isSaving}
                  error={errors[meta.field]}
                  ariaLabel={meta.label}
                />
              </div>
            );
          })}
        </div>

        <div className="flex justify-between pt-4 border-t">
          <div className="flex gap-2">
            <Button type="button" variant="outline" onClick={resetAllToEnv} disabled={isSaving}>
              Reset all to .env defaults
            </Button>
            {isDirty && (
              <Button type="button" variant="ghost" onClick={() => setDraft(initialDraft)} disabled={isSaving}>
                Cancel
              </Button>
            )}
          </div>
          <Button type="button" onClick={save} disabled={!isDirty || hasErrors || isSaving}>
            {isSaving && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
            Save Changes
          </Button>
        </div>
      </CardContent>
    </Card>
  );
}
