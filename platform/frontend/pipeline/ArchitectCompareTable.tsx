// SPDX-License-Identifier: MPL-2.0
/**
 * Side-by-side comparison grid for the Architect's options (EVOLUTION-PLAN F3.5).
 *
 * ORDERING IS AN ARGUMENT, SO IT IS STATED OUT LOUD
 * -------------------------------------------------
 * Priced options sort by monthly USD ascending; options with NO price sort LAST and
 * carry a note saying why. Putting an unpriced design at the bottom (instead of
 * treating it as free) keeps "cheapest" meaningful - a $0 row would win every
 * comparison it appeared in while telling the reviewer nothing.
 *
 * Columns: design, monthly, annual, confidence, badges, top lever. The cheapest
 * priced row is highlighted and labelled so the winner is unmistakable.
 */
import React from 'react';
import { ArrowUpDown } from 'lucide-react';
import clsx from 'clsx';
import type { ArchitectOption } from '../services/architectService';
import { classifyBadge, formatUsd, toAmount, BADGE_CHIP } from './ArchitectOptionCard';

export interface SortableOption extends ArchitectOption {
  /** True when the backend could not price this option at all. */
  unpriced: boolean;
}

/**
 * Priced-first, ascending by monthly cost; unpriced rows keep their incoming order
 * at the tail. Stable enough to be asserted in a test, honest enough to trust.
 */
export const sortOptionsForComparison = (options: ArchitectOption[]): SortableOption[] => {
  const decorated: SortableOption[] = (options || []).map((option) => ({
    ...option,
    unpriced: toAmount(option?.est_monthly_usd) === null,
  }));

  const priced = decorated.filter((option) => !option.unpriced);
  const unpriced = decorated.filter((option) => option.unpriced);

  priced.sort((left, right) => {
    const a = toAmount(left.est_monthly_usd) ?? Number.POSITIVE_INFINITY;
    const b = toAmount(right.est_monthly_usd) ?? Number.POSITIVE_INFINITY;
    return a - b;
  });

  return [...priced, ...unpriced];
};

/** Biggest computed saving on an option, phrased for a table cell. */
const topLeverLabel = (option: ArchitectOption): string => {
  const levers = Array.isArray(option.levers) ? option.levers : [];
  const first = levers.find((lever) => lever && (lever.title || lever.id));
  if (!first) return '—';
  const savings = formatUsd(first.estimated_savings_usd_monthly);
  const title = first.title || first.id || 'unnamed lever';
  return savings ? `${title} (${savings}/mo)` : String(title);
};

export interface ArchitectCompareTableProps {
  options: ArchitectOption[];
  selectedId?: string | null;
  onSelect?: (option: ArchitectOption) => void;
  className?: string;
}

export const ArchitectCompareTable: React.FC<ArchitectCompareTableProps> = ({
  options,
  selectedId = null,
  onSelect,
  className = '',
}) => {
  const rows = sortOptionsForComparison(options || []);
  const cheapestId = rows.length && !rows[0].unpriced ? rows[0].id : null;

  if (!rows.length) {
    return (
      <p
        data-testid="compare-empty"
        className={clsx('rounded-xl border border-dashed border-slate-300 p-6 text-center text-sm text-slate-500 dark:border-slate-700', className)}
      >
        Nothing to compare yet — ask the Architect for designs first.
      </p>
    );
  }

  return (
    <div
      data-testid="architect-compare-table"
      className={clsx(
        'overflow-x-auto rounded-2xl border border-slate-200 bg-white shadow-sm dark:border-slate-700 dark:bg-slate-800',
        className
      )}
    >
      <table className="min-w-full divide-y divide-slate-200 text-left text-xs dark:divide-slate-700">
        <caption className="sr-only">
          Comparison of the proposed architectures, cheapest priced option first. Designs
          without a price sort last and are never shown as free.
        </caption>
        <thead className="bg-slate-50 dark:bg-slate-900/40">
          <tr>
            {[
              { key: 'design', label: 'Design' },
              { key: 'monthly', label: 'Monthly' },
              { key: 'annual', label: 'Annual' },
              { key: 'confidence', label: 'Confidence' },
              { key: 'badges', label: 'Badges' },
              { key: 'lever', label: 'Top lever' },
            ].map((column) => (
              <th
                key={column.key}
                scope="col"
                className="whitespace-nowrap px-4 py-2.5 text-[10px] font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400"
              >
                {column.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100 dark:divide-slate-700/60">
          {rows.map((option, index) => {
            const isCheapest = option.id === cheapestId;
            const isSelected = Boolean(selectedId) && option.id === selectedId;
            const monthly = formatUsd(option.est_monthly_usd);
            return (
              <tr
                key={option.id}
                data-testid="compare-row"
                data-option-id={option.id}
                data-cheapest={isCheapest ? 'true' : 'false'}
                data-unpriced={option.unpriced ? 'true' : 'false'}
                className={clsx(
                  'align-top transition',
                  isCheapest
                    ? 'bg-emerald-50/70 dark:bg-emerald-950/20'
                    : option.unpriced
                    ? 'bg-amber-50/40 dark:bg-amber-950/10'
                    : 'bg-white dark:bg-slate-800'
                )}
              >
                <th scope="row" className="px-4 py-3 font-semibold text-slate-800 dark:text-slate-100">
                  <span className="flex flex-wrap items-center gap-1.5">
                    <ArrowUpDown className="h-3 w-3 shrink-0 text-slate-300" aria-hidden="true" />
                    <span>{option.title}</span>
                    {isCheapest ? (
                      <span
                        data-testid="cheapest-marker"
                        className="rounded-full border border-emerald-300 bg-emerald-100 px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-wide text-emerald-700 dark:border-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300"
                      >
                        cheapest
                      </span>
                    ) : null}
                    {isSelected ? (
                      <span className="rounded-full border border-sky-300 bg-sky-50 px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-wide text-sky-700 dark:border-sky-700 dark:bg-sky-950/40 dark:text-sky-300">
                        selected
                      </span>
                    ) : null}
                  </span>
                  <span className="mt-0.5 block font-mono text-[10px] font-normal text-slate-400">
                    #{index + 1} · {option.recipe_slug}/{option.variant_key}
                  </span>
                </th>

                <td className="whitespace-nowrap px-4 py-3">
                  {monthly === null ? (
                    <span className="flex flex-col gap-0.5">
                      <span
                        data-testid="compare-unknown-cost"
                        className="w-fit rounded-full border border-amber-300 bg-amber-50 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide text-amber-700 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-300"
                      >
                        unknown
                      </span>
                      <span className="text-[10px] italic text-amber-700 dark:text-amber-400">
                        {option.note || 'no catalogue price — fail-closed, not $0'}
                      </span>
                    </span>
                  ) : (
                    <span className="font-mono font-bold text-slate-800 dark:text-slate-100">{monthly}</span>
                  )}
                </td>

                <td className="whitespace-nowrap px-4 py-3 font-mono text-slate-600 dark:text-slate-300">
                  {formatUsd(option.est_annual_usd) || '—'}
                </td>

                <td className="whitespace-nowrap px-4 py-3">
                  <span
                    data-testid="compare-confidence"
                    className="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] font-semibold text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300"
                  >
                    {option.confidence || 'low'}
                  </span>
                </td>

                <td className="px-4 py-3">
                  {option.badges?.length ? (
                    <span className="flex flex-wrap gap-1">
                      {option.badges.map((badge) => (
                        <span
                          key={`${option.id}-${badge}`}
                          data-testid="compare-badge"
                          data-tone={classifyBadge(badge)}
                          className={clsx('rounded-full border px-1.5 py-0.5 text-[9px] font-semibold', BADGE_CHIP[classifyBadge(badge)])}
                        >
                          {badge}
                        </span>
                      ))}
                    </span>
                  ) : (
                    <span className="text-slate-300">—</span>
                  )}
                </td>

                <td className="px-4 py-3 text-slate-600 dark:text-slate-300">
                  <span data-testid="compare-top-lever">{topLeverLabel(option)}</span>
                  {onSelect ? (
                    <button
                      type="button"
                      onClick={() => onSelect(option)}
                      disabled={Boolean(selectedId) && selectedId === option.id}
                      aria-label={`Select this design: ${option.title}`}
                      data-testid="compare-select-button"
                      className="mt-1 block rounded-md border border-slate-200 px-2 py-1 text-[10px] font-bold text-slate-600 hover:border-brand-primary hover:text-brand-primary disabled:opacity-50 dark:border-slate-700 dark:text-slate-300"
                    >
                      {selectedId === option.id ? 'Selected' : 'Select'}
                    </button>
                  ) : null}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <p className="border-t border-slate-100 px-4 py-2 text-[10px] text-slate-400 dark:border-slate-700 dark:text-slate-500">
        Note: designs without a catalogue price sort last and are excluded from the total —
        an unknown cost is never displayed as $0.
      </p>
    </div>
  );
};

export default ArchitectCompareTable;
