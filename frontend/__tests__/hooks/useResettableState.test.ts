/**
 * useResettableState (#691 Phase 3 PR4).
 */
import { describe, it, expect } from 'vitest';
import { act, renderHook } from '@testing-library/react';

import { useResettableState } from '@/hooks/useResettableState';

describe('useResettableState', () => {
  it('keeps local edits until the source changes', () => {
    const first = { a: 1 };
    const { result, rerender } = renderHook(({ source }) => useResettableState(source), {
      initialProps: { source: first },
    });
    expect(result.current[0]).toBe(first);

    act(() => result.current[1]({ a: 2 }));
    expect(result.current[0]).toEqual({ a: 2 });

    rerender({ source: first });
    expect(result.current[0]).toEqual({ a: 2 });

    const second = { a: 3 };
    rerender({ source: second });
    expect(result.current[0]).toBe(second);

    act(() => result.current[1]((prev) => ({ a: prev.a + 1 })));
    expect(result.current[0]).toEqual({ a: 4 });
  });
});
