// SPDX-License-Identifier: MPL-2.0
/**
 * PipelineRibbon — T5: compact pipeline strip mounted between the IDE header
 * bar and the session-notice banner. Replaces the old bottom-dock Pipeline /
 * Plan / Apply tabs: the dock now carries only Logs + Problems, while this
 * ribbon hosts the stage runner plus (with a connected session) the plan and
 * apply sections.
 *
 * Discipline (mirrors BottomDock):
 *   - Keep-alive sections: EVERY section body stays mounted; inactive ones are
 *     hidden via display:none so stage timers, mount probes and handlers keep
 *     parity across section switches.
 *   - Pulse: whenever the `pulse` prop changes the root briefly applies
 *     Tailwind's animate-pulse for 1.2s; `data-pulse={pulse}` lets tests assert
 *     the increment without poking at classes.
 *   - All colors via --theme-* tokens (no new CSS file).
 */
import React, { useEffect, useRef, useState } from 'react';
import { ChevronDown, ChevronUp } from 'lucide-react';

/** One ribbon section (stage runner, plan, apply …). */
export interface RibbonSection {
  /** Stable id — also used for `data-testid="ribbon-section-<id>"`. */
  id: string;
  /** Segmented-control label. */
  label: string;
  /** Optional trailing badge chip (+N counts, status dots). */
  badge?: React.ReactNode;
  /** Section body — kept mounted (keep-alive) while the ribbon is expanded. */
  content: React.ReactNode;
}

/** Optional primary action rendered in the bar. */
export interface RibbonCta {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  /** Inline explanation shown next to a disabled CTA. */
  disabledReason?: string;
  /** Short summary rendered beside the button. */
  summary?: React.ReactNode;
}

export interface PipelineRibbonProps {
  /** Compact one-line status (e.g. "3/6 stages passed"). */
  statusLine: string;
  /** Optional primary action. */
  cta?: RibbonCta;
  /**
   * T6: optional STACK of CTAs (hybrid pipelines — infra row above, CM row
   * below). When provided (non-empty) it REPLACES the single `cta`; consumers
   * pass exactly one of the two. Each row keeps the same inline-disabled-reason
   * contract as `cta` (never tooltip-only).
   */
  ctaStack?: RibbonCta[];
  /** Optional trailing overflow slot (menus, secondary actions). */
  overflow?: React.ReactNode;
  /** Optional simulation watermark badge. */
  simBadge?: React.ReactNode;
  /** Monotonic counter — every change pulses the ribbon for 1.2s. */
  pulse?: number;
  /** Registered sections (first one is active by default). */
  sections: RibbonSection[];
  /** Starts collapsed unless true. */
  defaultExpanded?: boolean;
}

const PULSE_MS = 1200;

const PipelineRibbon: React.FC<PipelineRibbonProps> = ({
  statusLine,
  cta,
  ctaStack,
  overflow,
  simBadge,
  pulse = 0,
  sections,
  defaultExpanded = false,
}) => {
  const [expanded, setExpanded] = useState(defaultExpanded);
  const [activeSectionId, setActiveSectionId] = useState<string>(() => sections[0]?.id ?? '');
  const [pulsing, setPulsing] = useState(false);
  const prevPulseRef = useRef(pulse);
  const pulseTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Pulse on CHANGE of the counter only (initial mount never pulses).
  useEffect(() => {
    if (pulse === prevPulseRef.current) return;
    prevPulseRef.current = pulse;
    setPulsing(true);
    if (pulseTimerRef.current) clearTimeout(pulseTimerRef.current);
    pulseTimerRef.current = setTimeout(() => setPulsing(false), PULSE_MS);
  }, [pulse]);

  useEffect(
    () => () => {
      if (pulseTimerRef.current) clearTimeout(pulseTimerRef.current);
    },
    []
  );

  // Keep the active section valid when the registry changes (plan/apply come
  // and go with the connected session).
  useEffect(() => {
    if (sections.length > 0 && !sections.some((section) => section.id === activeSectionId)) {
      setActiveSectionId(sections[0].id);
    }
  }, [sections, activeSectionId]);

  return (
    <div
      data-testid="pipeline-ribbon"
      data-pulse={pulse}
      className={`flex flex-col shrink-0 ${pulsing ? 'animate-pulse' : ''}`}
      style={{
        background: 'var(--theme-dock-bg)',
        borderBottom: '1px solid var(--theme-dock-border)',
      }}
    >
      {/* Bar (~44px) */}
      <div className="flex items-center gap-2 px-4 h-11 shrink-0 select-none">
        <span className="text-xs font-semibold text-[var(--theme-tx)] truncate">{statusLine}</span>
        {simBadge}
        {overflow}
        <div className="flex-1" />
        {(() => {
          const renderRow = (row: RibbonCta) => (
            <>
              {row.summary}
              <button
                type="button"
                onClick={row.onClick}
                disabled={row.disabled}
                className="px-3 py-1 rounded-md text-xs font-bold bg-[var(--theme-brand)] text-white hover:bg-orange-600 disabled:opacity-50 transition-all active:scale-95"
              >
                {row.label}
              </button>
              {row.disabled && row.disabledReason && (
                <span
                  data-testid="ribbon-cta-reason"
                  className="text-xs text-[var(--theme-statusbar-text)]"
                >
                  {row.disabledReason}
                </span>
              )}
            </>
          );
          if (ctaStack && ctaStack.length > 0) {
            // T6 hybrid: one stacked row per track CTA (infra above, CM below).
            return (
              <div className="flex flex-col items-end gap-1">
                {ctaStack.map((row, index) => (
                  <div
                    key={`${row.label}-${index}`}
                    data-testid={`ribbon-cta-row-${index}`}
                    className="flex items-center gap-2"
                  >
                    {renderRow(row)}
                  </div>
                ))}
              </div>
            );
          }
          return cta ? <div className="flex items-center gap-2">{renderRow(cta)}</div> : null;
        })()}
        <button
          type="button"
          data-testid="ribbon-toggle"
          aria-expanded={expanded}
          aria-label={expanded ? 'Collapse pipeline ribbon' : 'Expand pipeline ribbon'}
          onClick={() => setExpanded((open) => !open)}
          className="p-1 rounded text-[var(--theme-statusbar-text)] hover:text-[var(--theme-tx)] transition-colors"
        >
          {expanded ? <ChevronDown size={14} /> : <ChevronUp size={14} />}
        </button>
      </div>

      {/* Body — keep-alive: mounted even while collapsed (hidden via
          display:none) so stage timers/probes keep parity; role/text queries
          skip the hidden subtree, so consumers must expand to interact. */}
      <div
        data-testid="ribbon-body"
        style={expanded ? undefined : { display: 'none' }}
        className="flex flex-col min-h-0"
      >
        {/* Segmented control */}
        <div
          className="flex items-center gap-1 px-4 py-1.5"
          style={{ borderTop: '1px solid var(--theme-dock-border)' }}
        >
          {sections.map((section) => {
            const active = section.id === activeSectionId;
            return (
              <button
                key={section.id}
                type="button"
                data-testid={`ribbon-section-${section.id}`}
                aria-pressed={active}
                onClick={() => setActiveSectionId(section.id)}
                className={`px-2 py-0.5 text-[11px] font-semibold rounded transition-colors inline-flex items-center gap-1 ${
                  active
                    ? 'text-[var(--theme-ai)]'
                    : 'text-[var(--theme-statusbar-text)] hover:text-[var(--theme-tx)]'
                }`}
                style={active ? { background: 'var(--theme-ai-soft)' } : undefined}
              >
                {section.label}
                {section.badge != null && (
                  <span className="px-1 rounded-full text-[10px] font-bold bg-[var(--theme-dock-handle)] text-[var(--theme-tx)]">
                    {section.badge}
                  </span>
                )}
              </button>
            );
          })}
        </div>

        {/* Section bodies — every section stays mounted (keep-alive). */}
        <div className="min-h-0 overflow-auto px-4 pb-3">
          {sections.map((section) => {
            const active = section.id === activeSectionId;
            return (
              <div
                key={section.id}
                data-testid={`ribbon-pane-${section.id}`}
                aria-hidden={!active}
                style={active ? undefined : { display: 'none' }}
              >
                {section.content}
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
};

export default PipelineRibbon;
