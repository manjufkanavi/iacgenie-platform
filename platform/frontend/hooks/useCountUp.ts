// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R7 — useCountUp: glide a KPI number from its previous value to the new
 * target (0 -> value on mount) with a cubic ease-out over 250 ms.
 *
 * Capability-gated like components/Reveal: SSR, bare jsdom (no matchMedia /
 * no rAF), or an OS prefers-reduced-motion setting all render the FINAL value
 * instantly — a number is never held at zero for someone who cannot see the
 * animation. Only text content changes (digits are tabular-nums at the call
 * site), so there is no layout shift.
 */
import { useEffect, useRef, useState } from 'react';

/** Motion budget: 100–300 ms, ease-out. Mirrors lib/motion's entrance feel. */
const COUNT_UP_DURATION_MS = 250;

function canAnimate(): boolean {
  if (typeof window === 'undefined') return false;
  if (typeof window.matchMedia !== 'function') return false;
  if (typeof window.requestAnimationFrame !== 'function') return false;
  return !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/** Cubic ease-out — decelerates into the final value like lib/motion's EASE_OUT. */
const easeOutCubic = (t: number): number => 1 - Math.pow(1 - t, 3);

export function useCountUp(target: number): number {
  const [display, setDisplay] = useState<number>(() => (canAnimate() ? 0 : target));
  // Latest committed display value — the animation's origin when `target`
  // changes (a refetch glides old->new instead of flashing back to 0).
  const displayRef = useRef(display);
  displayRef.current = display;

  useEffect(() => {
    if (!canAnimate()) {
      setDisplay(target);
      return;
    }
    const from = displayRef.current;
    if (from === target) {
      setDisplay(target);
      return;
    }

    let frameId = 0;
    let start: number | null = null;

    const tick = (timestamp: number): void => {
      if (start === null) start = timestamp;
      const progress = Math.min(1, (timestamp - start) / COUNT_UP_DURATION_MS);
      setDisplay(Math.round(from + (target - from) * easeOutCubic(progress)));
      if (progress < 1) {
        frameId = window.requestAnimationFrame(tick);
      }
    };

    frameId = window.requestAnimationFrame(tick);
    return () => window.cancelAnimationFrame(frameId);
  }, [target]);

  return display;
}

export default useCountUp;
