// SPDX-License-Identifier: MPL-2.0
/**
 * THE single shared SIMULATED watermark token (VFY-3.4 §7).
 *
 * Both reserved surfaces consume this component so the honesty wording can never
 * drift between them:
 *   1. the Apply stage node in `TofuWorkflowStatusBar` (`applySimulatedBadge` slot),
 *   2. the header of `SimulatedApplySection` (plus its confirm modal).
 *
 * Copy discipline: every pixel here states plainly that the run targets Floci — a
 * LOCAL AWS emulator — and that no real cloud is touched. Never dress this up as a
 * production capability.
 */
import React from 'react';
import { FlaskConical } from 'lucide-react';

/** Canonical long-form watermark text (tooltip + status-bar prefixes). */
export const SIM_WATERMARK_TOKEN = 'SIMULATED · Floci local AWS — no real cloud';

/** Compact form for tight rails/chips. */
export const SIM_WATERMARK_SHORT = 'SIMULATED · Floci';

const DEFAULT_TITLE =
  'Apply runs against Floci, a local AWS emulator (:4566). Nothing touches a real cloud.';

export interface SimulatedWatermarkBadgeProps {
  /** Short label ("SIMULATED · Floci") instead of the canonical token. */
  compact?: boolean;
  /** Extra classes appended to the pill (responsiveness, spacing, …). */
  className?: string;
  /** Hover explanation; defaults to the honest Floci sentence. */
  title?: string;
  /**
   * Explicit label override (P2.2). Defaults to the canonical tokens so every
   * existing surface stays byte-identical; only surfaces whose execution
   * reality differs (e.g. the container-native CM dry-run) pass their own.
   */
  label?: string;
}

/**
 * Small amber pill marking any surface whose effects land in Floci only.
 */
export const SimulatedWatermarkBadge: React.FC<SimulatedWatermarkBadgeProps> = ({
  compact = false,
  className = '',
  title,
  label,
}) => {
  const classes = ['inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs',
    'font-bold bg-amber-500/10 text-amber-600 dark:text-amber-400 border border-amber-500/40'];
  if (className) classes.push(className);
  return (
    <span data-testid="sim-watermark-badge" title={title ?? DEFAULT_TITLE} className={classes.join(' ')}>
      <FlaskConical size={10} aria-hidden="true" />
      {label ?? (compact ? SIM_WATERMARK_SHORT : SIM_WATERMARK_TOKEN)}
    </span>
  );
};

const OVERLAY_ROWS = 6;
const OVERLAY_REPEATS = 8;

export interface SimulatedWatermarkOverlayProps {
  /** Extra classes for the positioning container. */
  className?: string;
}

/**
 * Decorative "SIMULATED" wash tiled behind a section body: absolutely positioned,
 * inert to pointers, ~6% opacity, rotated. Pure spans/CSS — no images, no canvas,
 * so it costs nothing and can never intercept a click.
 */
export const SimulatedWatermarkOverlay: React.FC<SimulatedWatermarkOverlayProps> = ({
  className = '',
}) => (
  <div
    aria-hidden="true"
    data-testid="sim-watermark-overlay"
    className={`pointer-events-none absolute inset-0 z-0 overflow-hidden select-none ${className}`.trim()}
    style={{ opacity: 0.06 }}
  >
    <div className="absolute -inset-1/4 flex flex-col justify-around -rotate-12">
      {Array.from({ length: OVERLAY_ROWS }).map((_row, rowIndex) => (
        <div
          key={rowIndex}
          className="whitespace-nowrap text-xs font-black uppercase tracking-[0.35em] text-amber-600 dark:text-amber-400"
          style={{ marginLeft: rowIndex % 2 === 0 ? '0' : '-10%' }}
        >
          {Array.from({ length: OVERLAY_REPEATS }).map((_repeat, repeatIndex) => (
            <span key={repeatIndex} className="mr-8">
              {SIM_WATERMARK_SHORT}
            </span>
          ))}
        </div>
      ))}
    </div>
  </div>
);

export default SimulatedWatermarkBadge;
