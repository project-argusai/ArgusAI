/**
 * Live Protect stream status (#691 Phase 3 PR4).
 *
 * Presentational view of GET /api/v1/cameras/{id}/stream-status. When the
 * server's PROTECT_STREAM_ENABLED switch is off it shows a quiet "off" state
 * rather than an error. `last_error` is a short sanitized code; anything that
 * does not look like one is not rendered.
 */

'use client';

import { Activity, AlertTriangle, PowerOff } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { formatBytes, sanitizeStreamErrorCode } from '@/lib/stream-config';
import type { CameraStreamStatus, StreamChannel } from '@/types/stream-config';

const CHANNEL_LABELS: Record<StreamChannel, string> = {
  low: 'Low',
  medium: 'Medium',
  high: 'High',
};

function channelLabel(channel: StreamChannel | null | undefined): string {
  return channel ? CHANNEL_LABELS[channel] ?? channel : '—';
}

function StatusRow({ label, value, testId }: { label: string; value: string; testId: string }) {
  return (
    <div className="flex items-center justify-between gap-4 py-1.5 text-sm">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="font-medium tabular-nums" data-testid={testId}>
        {value}
      </dd>
    </div>
  );
}

export function StreamStatusPanel({ status }: { status: CameraStreamStatus }) {
  const enabled = status.effective_config?.enabled ?? false;
  const lastError = sanitizeStreamErrorCode(status.last_error);

  if (!enabled) {
    return (
      <div className="flex items-start gap-3 p-3 rounded-lg border bg-muted/50" data-testid="stream-status-disabled">
        <PowerOff className="h-4 w-4 mt-0.5 text-muted-foreground" />
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <span className="text-sm font-medium">Protect streaming is off</span>
            <Badge variant="outline">Disabled</Badge>
          </div>
          <p className="text-xs text-muted-foreground">
            The server&apos;s <code>PROTECT_STREAM_ENABLED</code> switch is off, so events use Protect
            snapshots and clips. The settings below are saved and take effect once streaming is enabled.
          </p>
        </div>
      </div>
    );
  }

  if (!status.active) {
    return (
      <div className="space-y-2" data-testid="stream-status-inactive">
        <div className="flex items-center gap-2">
          <span className="h-2.5 w-2.5 rounded-full bg-gray-400" />
          <span className="text-sm font-medium">No stream reader running</span>
          <Badge variant="secondary">Inactive</Badge>
        </div>
        <p className="text-xs text-muted-foreground">
          Streaming is enabled on the server, but no reader is running for this camera yet (it may be
          disabled or still starting).
        </p>
        {lastError && (
          <p className="flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-400">
            <AlertTriangle className="h-3.5 w-3.5" />
            Last error: <code data-testid="stream-status-last-error">{lastError}</code>
          </p>
        )}
      </div>
    );
  }

  return (
    <div className="space-y-3" data-testid="stream-status-active">
      <div className="flex items-center gap-2">
        <span
          className={`h-2.5 w-2.5 rounded-full ${status.connected ? 'bg-green-500' : 'bg-amber-500'}`}
        />
        <span className="text-sm font-medium">{status.connected ? 'Connected' : 'Reconnecting'}</span>
        <Badge variant={status.connected ? 'default' : 'secondary'}>
          <Activity />
          {status.connected ? 'Live' : 'Retrying'}
        </Badge>
      </div>
      <dl className="divide-y rounded-lg border px-3">
        <StatusRow label="Detector channel" value={channelLabel(status.channel)} testId="stream-status-channel" />
        <StatusRow
          label="Measured rate"
          value={`${(status.measured_fps ?? 0).toFixed(1)} fps`}
          testId="stream-status-fps"
        />
        <StatusRow
          label="Ring buffer"
          value={status.ring_active ? `Active (${channelLabel(status.ring_channel)})` : 'Off'}
          testId="stream-status-ring"
        />
        {status.ring_active && (
          <>
            <StatusRow
              label="Ring depth"
              value={`${(status.ring_depth_seconds ?? 0).toFixed(1)} s`}
              testId="stream-status-ring-depth"
            />
            <StatusRow label="Ring size" value={formatBytes(status.ring_bytes)} testId="stream-status-ring-bytes" />
          </>
        )}
        <StatusRow
          label="Reconnects"
          value={String(status.reconnect_count ?? 0)}
          testId="stream-status-reconnects"
        />
      </dl>
      {lastError && (
        <p className="flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-400">
          <AlertTriangle className="h-3.5 w-3.5" />
          Last error: <code data-testid="stream-status-last-error">{lastError}</code>
        </p>
      )}
    </div>
  );
}
