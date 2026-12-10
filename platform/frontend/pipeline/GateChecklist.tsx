// SPDX-License-Identifier: MPL-2.0
/**
 * GateChecklist — the deterministic-gate scoreboard for a remediation proposal
 * (EVOLUTION-PLAN §F7.11, gate runners F7.4-F7.7).
 *
 * WHY IT ALWAYS SHOWS FIVE ROWS: a gate that never ran is the single most
 * dangerous silence in this feature. Dropping the row would let "no news" read as
 * "all good", so every gate G1-G4 + the dual-model critique always occupies a row;
 * a gate the server knows nothing about renders as PENDING with "Not evaluated
 * yet." instead of disappearing.
 *
 * Denial reasons are disclosed on demand (explainable denials, F7.13) rather than
 * dumped flat: the toggle is offered whenever there is something to explain —
 * any recorded reason, or a FAILED verdict (a failure with an empty reason list is
 * still accountable, it just admits "No reasons recorded.").
 *
 * Presentational only: every word and number comes from the `gates` prop.
 */
import React, { useMemo, useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';

import type { GateId, GateResult, GateVerdict } from '../services/remediationService';

export interface GateChecklistProps {
  gates: GateResult[];
  className?: string;
}

/** Ordered spine of the loop; anything else the server invents trails behind. */
const ORDERED_GATES: GateId[] = ['g1', 'g2', 'g3', 'g4', 'critique'];

const GATE_LABELS: Record<string, string> = {
  g1: 'Syntax & format',
  g2: 'Policy',
  g3: 'Semantic plan check',
  g4: 'Sandbox apply',
  critique: 'Dual-model critique',
};

/**
 * Friendly name for a gate id (unknown ids fall back to the raw server value).
 * Exported so sibling surfaces (the proposal card's blocked-banner) name the very
 * same gate the checklist row names — one vocabulary, never two.
 */
export function gateLabel(id: string): string {
  return GATE_LABELS[id] ?? id;
}

const VERDICT_BADGES: Record<GateVerdict, { label: string; classes: string }> = {
  pass: {
    label: 'Passed',
    classes:
      'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-900',
  },
  fail: {
    label: 'Failed',
    classes:
      'bg-red-50 text-red-700 border-red-200 dark:bg-red-950/40 dark:text-red-300 dark:border-red-900',
  },
  warn: {
    label: 'Warning',
    classes:
      'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/40 dark:text-amber-300 dark:border-amber-900',
  },
  pending: {
    label: 'Pending',
    classes:
      'bg-slate-50 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700 animate-pulse',
  },
  skipped: {
    label: 'Skipped',
    classes:
      'bg-gray-50 text-gray-600 border-gray-200 dark:bg-gray-800 dark:text-gray-400 dark:border-gray-700',
  },
};

const UNKNOWN_VERDICT_CLASSES = VERDICT_BADGES.pending;

const dash = (value: string | null | undefined): string =>
  value === null || value === undefined || value === '' ? '—' : value;

interface ResolvedRow {
  id: string;
  label: string;
  verdict: GateVerdict;
  reasons: string[];
  ranAt: string | null;
  /** False when the server never reported this gate ⇒ render it as unevaluated. */
  evaluated: boolean;
}

const resolveRows = (incoming: GateResult[] | null | undefined): ResolvedRow[] => {
  const provided = Array.isArray(incoming) ? incoming : [];
  const byId = new Map<string, GateResult>();
  provided.forEach((result) => {
    if (result && typeof result.gate === 'string' && result.gate) {
      byId.set(result.gate, result); // duplicate ids: last writer wins
    }
  });

  // Stable tail: unknown gate ids sort alphabetically so the row order never jitters.
  const extras = Array.from(byId.keys())
    .filter((id) => ORDERED_GATES.indexOf(id as GateId) === -1)
    .sort();

  const ids: string[] = [...ORDERED_GATES, ...extras];

  return ids.map((id) => {
    const found = byId.get(id);
    if (!found) {
      return {
        id,
        label: gateLabel(id),
        verdict: 'pending' as GateVerdict,
        reasons: [],
        ranAt: null,
        evaluated: false,
      };
    }
    const verdict: GateVerdict = found.verdict ?? 'pending';
    return {
      id,
      label: gateLabel(id),
      verdict,
      reasons: Array.isArray(found.reasons) ? found.reasons : [],
      ranAt: found.ran_at ?? null,
      evaluated: true,
    };
  });
};

interface GateRowProps {
  row: ResolvedRow;
}

const GateRow: React.FC<GateRowProps> = ({ row }) => {
  const [expanded, setExpanded] = useState(false);
  const badge = VERDICT_BADGES[row.verdict] ?? UNKNOWN_VERDICT_CLASSES;
  const regionId = `gate-reasons-${row.id}`;
  // Nothing to disclose ⇒ no affordance, except for failures which always owe an answer.
  const disclosable = row.reasons.length > 0 || row.verdict === 'fail';

  return (
    <li className="px-3 py-2">
      <div className="flex items-center gap-2">
        <span className="shrink-0 rounded border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] uppercase text-slate-500 dark:text-slate-400">
          {row.id}
        </span>
        <span className="min-w-0 flex-1 truncate text-xs font-medium text-slate-700 dark:text-slate-300">
          {row.label}
        </span>
        <span
          className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${badge.classes}`}
        >
          {badge.label}
        </span>
        <span className="shrink-0 font-mono text-[10px] text-slate-400 dark:text-slate-500">
          {dash(row.ranAt)}
        </span>
        {disclosable && (
          <button
            type="button"
            aria-expanded={expanded}
            aria-controls={regionId}
            aria-label={expanded ? `Hide ${row.label} details` : `Show ${row.label} details`}
            onClick={() => setExpanded((prev) => !prev)}
            className="shrink-0 rounded p-0.5 text-slate-500 hover:text-slate-900 dark:hover:text-slate-100 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
          >
            {expanded ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
          </button>
        )}
      </div>

      {!row.evaluated && (
        <p className="mt-1 pl-1 text-[11px] italic text-slate-500 dark:text-slate-500">
          Not evaluated yet.
        </p>
      )}

      {disclosable && (
        <div id={regionId} className="mt-1 pl-1">
          {expanded &&
            (row.reasons.length > 0 ? (
              <ul className="space-y-0.5 border-l border-slate-200 dark:border-slate-700 pl-2">
                {row.reasons.map((reason, index) => (
                  <li
                    key={`${row.id}-reason-${index}`}
                    className="text-[11px] text-slate-600 dark:text-slate-400"
                  >
                    {reason}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-[11px] italic text-slate-500 dark:text-slate-500">
                No reasons recorded.
              </p>
            ))}
        </div>
      )}
    </li>
  );
};

const GateChecklist: React.FC<GateChecklistProps> = ({ gates, className = '' }) => {
  const rows = useMemo(() => resolveRows(gates), [gates]);
  const passed = rows.filter((row) => row.verdict === 'pass').length;
  const failed = rows.filter((row) => row.verdict === 'fail').length;

  return (
    <section
      aria-label="Gate checklist"
      className={`rounded-lg border border-slate-200 dark:border-slate-700 overflow-hidden ${className}`}
    >
      <div className="px-3 py-2 bg-slate-50 dark:bg-slate-800/50 border-b border-slate-200 dark:border-slate-700">
        <h3 className="text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
          Deterministic gates
        </h3>
        <p className="mt-0.5 text-xs text-slate-600 dark:text-slate-400">
          {passed} of {ORDERED_GATES.length} gates passed
          {failed > 0 && (
            <span className="text-red-600 dark:text-red-400">, {failed} failed</span>
          )}
        </p>
      </div>
      <ul className="divide-y divide-slate-100 dark:divide-slate-800">
        {rows.map((row) => (
          <GateRow key={row.id} row={row} />
        ))}
      </ul>
    </section>
  );
};

export { GateChecklist };
export default GateChecklist;
