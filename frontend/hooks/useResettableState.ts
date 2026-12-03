/**
 * Local state that resets whenever its source value changes (#691 Phase 3 PR4).
 *
 * Uses React's "adjust state while rendering" pattern instead of a
 * setState-in-effect, so a new server value replaces the local edit without an
 * extra cascading render.
 */

'use client';

import { useCallback, useState, type SetStateAction } from 'react';

export function useResettableState<T>(source: T): [T, (next: SetStateAction<T>) => void] {
  const [state, setState] = useState<{ source: T; value: T }>({ source, value: source });

  let current = state;
  if (!Object.is(state.source, source)) {
    current = { source, value: source };
    setState(current);
  }

  const setValue = useCallback((next: SetStateAction<T>) => {
    setState((prev) => ({
      ...prev,
      value: typeof next === 'function' ? (next as (p: T) => T)(prev.value) : next,
    }));
  }, []);

  return [current.value, setValue];
}
