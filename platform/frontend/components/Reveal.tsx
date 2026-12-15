// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R3 — mount + whileInView reveal wrapper.
 *
 * Degrades to a plain element whenever the environment cannot animate safely:
 * no window (SSR), no matchMedia (jsdom), no IntersectionObserver (jsdom /
 * ancient browsers), or the OS asks for reduced motion. Content is NEVER left
 * hidden because an observer never fired.
 */
import React from 'react';
import { motion } from 'framer-motion';
import type { Variants } from 'framer-motion';
import { cn } from '../lib/utils';
import { fadeUp } from '../lib/motion';

export interface RevealProps {
  children: React.ReactNode;
  className?: string;
  /** Seconds before the entrance starts — see `stagger()` in lib/motion. */
  delay?: number;
  /** Element to render; must have a framer-motion counterpart. */
  as?: 'div' | 'section' | 'article' | 'ul' | 'li';
  /** Entrance preset from lib/motion. Defaults to fadeUp. */
  preset?: Variants;
}

const MOTION_TAGS = {
  div: motion.div,
  section: motion.section,
  article: motion.article,
  ul: motion.ul,
  li: motion.li,
} as const;

function canAnimate(): boolean {
  if (typeof window === 'undefined') return false;
  if (typeof window.matchMedia !== 'function') return false;
  if (typeof window.IntersectionObserver !== 'function') return false;
  return !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

const Reveal: React.FC<RevealProps> = ({ children, className, delay = 0, as = 'div', preset = fadeUp }) => {
  if (!canAnimate()) {
    return React.createElement(as, { className }, children);
  }
  const MotionTag = MOTION_TAGS[as];
  return (
    <MotionTag
      className={cn(className)}
      initial="hidden"
      whileInView="visible"
      viewport={{ once: true, amount: 0.15 }}
      variants={preset}
      custom={delay}
    >
      {children}
    </MotionTag>
  );
};

export default Reveal;
