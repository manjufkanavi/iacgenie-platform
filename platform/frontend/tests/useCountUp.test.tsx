// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R7 — useCountUp: KPI numbers glide 0 -> value on mount and NEVER gate
 * content. Bare jsdom (no matchMedia) and prefers-reduced-motion both render
 * the final value instantly; the animated path is driven here through a
 * deterministic rAF queue, so assertions never depend on wall-clock timing.
 */
import { describe, expect, it, afterEach, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';

import useCountUp from '../hooks/useCountUp';

const stubMatchMedia = (matches: boolean) => {
  vi.stubGlobal(
    'matchMedia',
    vi.fn().mockImplementation((query: string) => ({
      matches,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  );
};

/** Deterministic rAF: callbacks queue up; flush(ts) runs them with an explicit timestamp. */
const stubRaf = () => {
  const queue: Array<(ts: number) => void> = [];
  vi.stubGlobal('requestAnimationFrame', vi.fn((cb: (ts: number) => void) => queue.push(cb)));
  vi.stubGlobal('cancelAnimationFrame', vi.fn());
  return {
    /** Run every queued frame callback with the given timestamp. */
    flush: (ts: number) => { queue.splice(0).forEach((cb) => cb(ts)); },
    /** Frames scheduled but not yet run. */
    pending: () => queue.length,
  };
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('useCountUp', () => {
  it('renders the final value instantly in bare jsdom (no matchMedia)', () => {
    const { result } = renderHook(() => useCountUp(42));
    expect(result.current).toBe(42);
  });

  it('renders the final value instantly and schedules no frames under reduced motion', () => {
    stubMatchMedia(true);
    const raf = stubRaf();
    const { result } = renderHook(() => useCountUp(42));
    expect(result.current).toBe(42);
    expect(raf.pending()).toBe(0);
  });

  it('glides 0 -> target with ease-out and lands exactly on target', () => {
    stubMatchMedia(false);
    const raf = stubRaf();
    const { result } = renderHook(() => useCountUp(100));

    // Mount: starts at zero with the first frame queued (not yet run).
    expect(result.current).toBe(0);
    expect(raf.pending()).toBe(1);

    act(() => { raf.flush(0); }); // first frame anchors start=0
    expect(result.current).toBe(0);

    act(() => { raf.flush(125); }); // half-time: cubic ease-out runs ahead of linear
    expect(result.current).toBeGreaterThan(0);
    expect(result.current).toBeLessThan(100);

    act(() => { raf.flush(250); }); // duration elapsed: exact landing, no further frames
    expect(result.current).toBe(100);
    expect(raf.pending()).toBe(0);
  });

  it('re-animates from the committed value when the target changes', () => {
    stubMatchMedia(false);
    const raf = stubRaf();
    const { result, rerender } = renderHook(({ target }: { target: number }) => useCountUp(target), {
      initialProps: { target: 10 },
    });

    act(() => { raf.flush(0); raf.flush(250); });
    expect(result.current).toBe(10);

    rerender({ target: 20 });
    expect(result.current).toBe(10); // origin committed; the new animation is queued
    expect(raf.pending()).toBe(1);

    act(() => { raf.flush(0); raf.flush(125); });
    expect(result.current).toBeGreaterThan(10);
    expect(result.current).toBeLessThan(20);

    act(() => { raf.flush(250); });
    expect(result.current).toBe(20);
    expect(raf.pending()).toBe(0);
  });
});
