// SPDX-License-Identifier: MPL-2.0
/**
 * ProblemsPane — collapsible "Problems" strip for the workspace panel (VFY-1.4).
 *
 * Pure presentation: everything rendered here arrives through `problems`. The
 * pane never fetches, never infers and never invents a message — it shows the
 * severity, the server-reported text, the locator and (optionally) the snippet.
 */
import React, { useEffect, useState } from 'react';
import { AlertCircle, AlertTriangle, ChevronDown, ChevronUp, Info } from 'lucide-react';
import type { NormalizedProblem, ProblemSeverity } from './diagnosticsMarkers';

export interface ProblemsPaneProps {
  problems: NormalizedProblem[];
  open: boolean;
  onToggle: () => void;
  onJump: (problem: NormalizedProblem) => void;
  className?: string;
  /**
   * P2c: when provided, Security-group rows gain a small "Fix with AI" button.
   * Absent => rendered markup is byte-identical to the pre-P2c pane.
   */
  onFixProblem?: (problem: NormalizedProblem) => void;
  /** P2c: when provided, the Security group header gains "Fix all with AI". */
  onFixGroup?: (group: ProblemGroup, problems: NormalizedProblem[]) => void;
}

const SEVERITY_GLYPH: Record<ProblemSeverity, React.ReactNode> = {
  error: <AlertCircle size={13} className="text-red-500 shrink-0" />,
  warning: <AlertTriangle size={13} className="text-amber-500 shrink-0" />,
  info: <Info size={13} className="text-sky-500 shrink-0" />,
};

/** `file:line:column` with the missing tail omitted rather than padded. */
const locate = (problem: NormalizedProblem): string => {
  const parts: string[] = [];
  if (typeof problem.file === 'string' && problem.file.trim()) parts.push(problem.file.trim());
  if (typeof problem.line === 'number' && Number.isFinite(problem.line)) parts.push(String(problem.line));
  if (typeof problem.column === 'number' && Number.isFinite(problem.column)) {
    parts.push(String(problem.column));
  }
  const locator = parts.join(':');
  return problem.source ? (locator ? `${locator} (${problem.source})` : `(${problem.source})`) : locator;
};

/**
 * P2b: minimal source grouping for the pane body. Pure + exported so tests can
 * pin the classification rules directly.
 */
export type ProblemGroup = 'Validate' | 'Security' | 'Lint' | 'Other';

const GROUP_ORDER: ProblemGroup[] = ['Validate', 'Security', 'Lint', 'Other'];

// T9: within-group severity ordering — errors first, then warnings, then infos.
const SEV_RANK: Record<ProblemSeverity, number> = { error: 0, warning: 1, info: 2 };

export function groupForSource(source: string | undefined): ProblemGroup {
  const normalized = typeof source === 'string' ? source.trim().toLowerCase() : '';
  if (!normalized) return 'Other';
  if (normalized.includes(' · ') || normalized.startsWith('trivy') || normalized.startsWith('checkov')) {
    return 'Security';
  }
  // T6: a bare 'tofu' source belongs with the validate stage (the old check
  // only matched 'opentofu'/'validator'/*validate* and dropped it to Other).
  if (
    normalized === 'opentofu' ||
    normalized === 'tofu' ||
    normalized === 'validator' ||
    normalized.includes('validate')
  ) {
    return 'Validate';
  }
  // T6: bare 'cookstyle' (a CM linter) lands in Lint even when a host feeds
  // the raw tool name instead of the 'cmLintSource' '<tool>-lint' chip.
  if (normalized.includes('lint') || normalized === 'cookstyle') return 'Lint';
  return 'Other';
}

const ProblemsPane: React.FC<ProblemsPaneProps> = ({
  problems,
  open,
  onToggle,
  onJump,
  className = '',
  onFixProblem,
  onFixGroup,
}) => {
  const list = Array.isArray(problems) ? problems : [];
  const errors = list.filter((problem) => problem.severity === 'error').length;
  const warnings = list.filter((problem) => problem.severity === 'warning').length;
  const infos = list.filter((problem) => problem.severity === 'info').length;

  // T9: severity-aware surface — group filter chips + j/k keyboard model.
  const [activeGroup, setActiveGroup] = useState<ProblemGroup | 'All'>('All');
  const [selectedIndex, setSelectedIndex] = useState(0);

  // Precomputed sections: group order stays Validate→Security→Lint→Other; the
  // severity sort is stable so first-seen order survives within a severity.
  const sections = (activeGroup === 'All' ? GROUP_ORDER : [activeGroup])
    .map((group) => ({
      group,
      items: list
        .filter((problem) => groupForSource(problem.source) === group)
        .sort((a, b) => SEV_RANK[a.severity] - SEV_RANK[b.severity]),
    }))
    .filter((section) => section.items.length > 0);
  const visible = sections.flatMap((section) => section.items);
  const safeIndex = visible.length === 0 ? -1 : Math.min(selectedIndex, visible.length - 1);
  const indexOfId = new Map(visible.map((problem, index) => [problem.id, index]));

  const handleBodyKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.metaKey || event.ctrlKey || event.altKey || visible.length === 0) return;
    if (event.key === 'j' || event.key === 'ArrowDown') {
      event.preventDefault();
      setSelectedIndex((index) => Math.min(index + 1, visible.length - 1));
    } else if (event.key === 'k' || event.key === 'ArrowUp') {
      event.preventDefault();
      setSelectedIndex((index) => Math.max(index - 1, 0));
    } else if (event.key === 'Enter') {
      const problem = visible[safeIndex];
      if (problem) {
        event.preventDefault(); // also suppresses native button activation -> exactly one onJump
        onJump(problem);
      }
    }
  };

  // Selection scroll effect — jsdom lacks scrollIntoView, hence the optional call.
  useEffect(() => {
    if (safeIndex < 0) return;
    document.getElementById(`problem-row-${visible[safeIndex].id}`)?.scrollIntoView?.({ block: 'nearest' });
  }, [safeIndex, visible]);

  return (
    <div
      aria-label="Problems"
      className={`border-t border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/90 select-none shrink-0 flex flex-col ${className}`}
    >
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        aria-controls="problems-pane-body"
        className="flex items-center gap-2 px-4 h-9 hover:bg-slate-100 dark:hover:bg-slate-800/60 transition-colors text-left"
      >
        {open ? (
          <ChevronDown size={14} className="text-slate-500 dark:text-slate-400" />
        ) : (
          <ChevronUp size={14} className="text-slate-500 dark:text-slate-400" />
        )}
        <span className="text-xs font-semibold text-slate-700 dark:text-slate-300">Problems</span>

        {errors > 0 && (
          <span className="px-1.5 py-0.5 rounded-full text-xs font-bold bg-red-500/15 text-red-600 dark:text-red-400 border border-red-500/30">
            {errors}
          </span>
        )}
        {warnings > 0 && (
          <span className="px-1.5 py-0.5 rounded-full text-xs font-bold bg-amber-500/15 text-amber-600 dark:text-amber-400 border border-amber-500/30">
            {warnings}
          </span>
        )}
        {infos > 0 && (
          <span className="px-1.5 py-0.5 rounded-full text-xs font-bold bg-sky-500/15 text-sky-600 dark:text-sky-400 border border-sky-500/30">
            {infos}
          </span>
        )}

        <span className="ml-auto text-xs font-mono text-slate-500 dark:text-slate-400">
          {list.length} total
        </span>
      </button>

      {open && (
        <div
          id="problems-pane-body"
          tabIndex={0}
          onKeyDown={handleBodyKeyDown}
          aria-activedescendant={safeIndex >= 0 ? `problem-row-${visible[safeIndex].id}` : undefined}
          className="max-h-40 overflow-y-auto border-t border-slate-200 dark:border-slate-800 divide-y divide-slate-100 dark:divide-slate-800/60"
        >
          {list.length === 0 ? (
            <p className="px-4 py-3 text-xs text-slate-500 dark:text-slate-400">No problems detected</p>
          ) : (
            <>
              {/* T9: clickable filter chips — labels only, NO counts (legacy
                  pill assertions depend on bare count text existing nowhere here). */}
              <div role="group" aria-label="Problem filters" className="flex flex-wrap items-center gap-1 px-4 py-1.5">
                {(['All', ...GROUP_ORDER] as const).map((g) => (
                  <button
                    key={g}
                    type="button"
                    data-testid={`problems-filter-${g.toLowerCase()}`}
                    aria-pressed={activeGroup === g}
                    onClick={() => setActiveGroup(g)}
                    className={`rounded-full px-2 py-0.5 text-[11px] font-semibold transition-colors ${
                      activeGroup === g
                        ? 'bg-slate-700 text-white dark:bg-slate-200 dark:text-slate-900'
                        : 'text-slate-500 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
                    }`}
                  >
                    {g}
                  </button>
                ))}
              </div>
              {sections.map(({ group, items }) => {
              const showFixAll = group === 'Security' && items.length > 0 && Boolean(onFixGroup);
              return (
                <React.Fragment key={group}>
                  <div
                    className={`px-4 py-1 text-xs font-semibold text-slate-500 dark:text-slate-400 bg-slate-50 dark:bg-slate-800/40${
                      showFixAll ? ' flex items-center justify-between gap-2' : ''
                    }`}
                  >
                    {group} ({items.length})
                    {showFixAll && (
                      <button
                        type="button"
                        onClick={() => onFixGroup?.(group, items)}
                        aria-label={`Fix all ${items.length} security problems with AI`}
                        className="text-xs font-semibold text-orange-600 dark:text-orange-400 hover:underline"
                      >
                        Fix all with AI
                      </button>
                    )}
                  </div>
                  {items.map((problem) => {
              const row = (
              <button
                key={problem.id}
                type="button"
                onClick={() => onJump(problem)}
                aria-label={`${problem.severity}: ${problem.message}`}
                id={`problem-row-${problem.id}`}
                data-testid={`problem-row-${problem.id}`}
                aria-selected={(indexOfId.get(problem.id) ?? -1) === safeIndex}
                className={`w-full flex flex-col items-start gap-0.5 px-4 py-2 text-left hover:bg-slate-100 dark:hover:bg-slate-800/60 transition-colors${
                  (indexOfId.get(problem.id) ?? -1) === safeIndex ? ' bg-slate-200/70 dark:bg-slate-700/50' : ''
                }`}
              >
                <span className="flex items-center gap-1.5 w-full min-w-0">
                  {SEVERITY_GLYPH[problem.severity]}
                  <span
                    title={problem.message}
                    className="text-xs text-slate-700 dark:text-slate-300 truncate"
                  >
                    {problem.message}
                  </span>
                  {locate(problem) && (
                    <span className="ml-auto shrink-0 pl-2 text-xs font-mono text-slate-500 dark:text-slate-400">
                      {locate(problem)}
                    </span>
                  )}
                </span>
                {typeof problem.snippet === 'string' && problem.snippet.trim() && (
                  <span className="pl-[19px] pr-2 text-xs font-mono italic text-slate-500 dark:text-slate-400 truncate w-full">
                    {problem.snippet}
                  </span>
                )}
              </button>
              );
                  // P2c: Security rows may offer an AI fix — the button sits OUTSIDE
                  // the row button (no nested buttons); the row's own jump stays live.
                  if (group === 'Security' && onFixProblem) {
                    return (
                      <div key={problem.id} className="flex items-stretch w-full">
                        <div className="flex-1 min-w-0">{row}</div>
                        <button
                          type="button"
                          onClick={(event) => {
                            event.stopPropagation();
                            onFixProblem(problem);
                          }}
                          aria-label={`Fix security problem with AI: ${problem.message}`}
                          className="shrink-0 self-center px-3 text-xs font-semibold text-orange-600 dark:text-orange-400 hover:underline"
                        >
                          Fix with AI
                        </button>
                      </div>
                    );
                  }
                  return <React.Fragment key={problem.id}>{row}</React.Fragment>;
                  })}
                </React.Fragment>
              );
            })}
            </>
          )}
        </div>
      )}

      {/* T9: keyboard hint — last child of the pane, only when there is something to navigate. */}
      {open && list.length > 0 && (
        <div data-testid="problems-kbd-hint" className="px-4 py-1 text-[10px] text-slate-400 dark:text-slate-500">
          j/k navigate · Enter jump
        </div>
      )}
    </div>
  );
};

export default ProblemsPane;
