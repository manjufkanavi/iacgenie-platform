// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R3 — shared motion presets. Transform + opacity only, 100–300 ms,
 * ease-out entrances (motion budget). App.tsx's <MotionConfig reducedMotion="user">
 * is the app-level safety net; components/Reveal.tsx adds the capability gate.
 */
import type { Transition, Variants } from 'framer-motion';

/** Tailwind's `ease-out` curve — entrances decelerate into place. */
export const EASE_OUT: [number, number, number, number] = [0, 0, 0.2, 1];

/** Rise 12 px + fade in. The default section entrance. */
export const fadeUp: Variants = {
  hidden: { opacity: 0, y: 12 },
  visible: (delay: number = 0) => ({
    opacity: 1,
    y: 0,
    transition: { duration: 0.25, ease: EASE_OUT, delay },
  }),
};

/** Fade in place — for surfaces where movement would read as noise. */
export const fadeIn: Variants = {
  hidden: { opacity: 0 },
  visible: (delay: number = 0) => ({
    opacity: 1,
    transition: { duration: 0.2, ease: EASE_OUT, delay },
  }),
};

/** Small pop-in for chips/badges/toasts appearing over content. */
export const scaleIn: Variants = {
  hidden: { opacity: 0, scale: 0.96 },
  visible: (delay: number = 0) => ({
    opacity: 1,
    scale: 1,
    transition: { duration: 0.2, ease: EASE_OUT, delay },
  }),
};

/** Stagger step (seconds) between siblings in a reveal group. */
export const STAGGER_STEP_S = 0.06;

/**
 * Delay (seconds) for the i-th sibling. Groups stay shallow so the tail of the
 * last entrance lands well inside the perception budget (~0.4 s worst case).
 */
export const stagger = (i: number): number => i * STAGGER_STEP_S;

/** Gentle spring for small interactive settles (presses, toggles) — never page entrances. */
export const springSoft: Transition = { type: 'spring', stiffness: 260, damping: 26 };
