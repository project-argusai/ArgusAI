/**
 * One Protect stream setting control (#691 Phase 3 PR4).
 *
 * Shared by the global Protect Stream Defaults card and the per-camera
 * override editor. A `null` value means "not overridden"; the first select
 * option (or a blank number field) represents that state.
 */

'use client';

import { RotateCcw } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import type { StreamDraftValue, StreamFieldMeta } from '@/lib/stream-config';

/** Select value for the "not overridden" option (Radix Select disallows ''). */
export const INHERIT_OPTION_VALUE = '__inherit__';

interface StreamFieldControlProps {
  id: string;
  meta: StreamFieldMeta;
  value: StreamDraftValue;
  onChange: (value: StreamDraftValue) => void;
  /** Label for the "not overridden" state, e.g. "Use .env default" or "Inherit". */
  inheritLabel: string;
  disabled?: boolean;
  error?: string;
  /** Accessible label for the control. */
  ariaLabel: string;
}

export function StreamFieldControl({
  id,
  meta,
  value,
  onChange,
  inheritLabel,
  disabled = false,
  error,
  ariaLabel,
}: StreamFieldControlProps) {
  const errorId = error ? `${id}-error` : undefined;

  if (meta.kind === 'number') {
    return (
      <div className="space-y-1">
        <div className="flex items-center gap-2">
          <Input
            id={id}
            type="number"
            inputMode="decimal"
            min={meta.min}
            max={meta.max}
            step={meta.step}
            value={value ?? ''}
            placeholder={inheritLabel}
            disabled={disabled}
            aria-label={ariaLabel}
            aria-invalid={error ? true : undefined}
            aria-describedby={errorId}
            onChange={(e) => onChange(e.target.value === '' ? null : e.target.value)}
            className="w-40"
          />
          {meta.unit && <span className="text-sm text-muted-foreground">{meta.unit}</span>}
          {value !== null && !disabled && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => onChange(null)}
              aria-label={`${inheritLabel}: ${meta.label}`}
            >
              <RotateCcw className="h-3.5 w-3.5" />
            </Button>
          )}
        </div>
        {error && (
          <p id={errorId} className="text-xs text-destructive" role="alert">
            {error}
          </p>
        )}
      </div>
    );
  }

  const options =
    meta.kind === 'boolean'
      ? [
          { value: 'true', label: 'On' },
          { value: 'false', label: 'Off' },
        ]
      : meta.options;

  return (
    <div className="space-y-1">
      <Select
        value={value ?? INHERIT_OPTION_VALUE}
        onValueChange={(next) => onChange(next === INHERIT_OPTION_VALUE ? null : next)}
        disabled={disabled}
      >
        <SelectTrigger id={id} className="w-64" aria-label={ariaLabel} aria-describedby={errorId}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={INHERIT_OPTION_VALUE}>{inheritLabel}</SelectItem>
          {options.map((option) => (
            <SelectItem key={option.value} value={option.value}>
              {option.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {error && (
        <p id={errorId} className="text-xs text-destructive" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}
