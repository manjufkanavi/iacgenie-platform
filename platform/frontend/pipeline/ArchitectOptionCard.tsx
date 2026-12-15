// SPDX-License-Identifier: MPL-2.0
/**
 * One Architect proposal, drawn as a priced card (EVOLUTION-PLAN F3.5).
 *
 * WHAT THIS CARD OWES THE REVIEWER
 * --------------------------------
 * - A PRICE WHEN THERE IS ONE, and an honest "unpriced — fail-closed" chip when the
 *   catalogue had no term. A null estimate is NEVER rendered as $0.
 * - WHERE THE NUMBER COMES FROM: a "prices as of <date>" stamp rides alongside every
 *   figure, because a stale price presented as fresh is worse than no price.
 * - WHY IT LOOKS LIKE THAT: badges are colour-coded by the trade-off they advertise
 *   (cheapest / resilient / fast / low-ops / best match), and the saving levers the
 *   pricing service computed are collapsible rather than shouted.
 * - HOW MUCH WE TRUST IT: a confidence chip plus a validation dot that distinguishes
 *   "structural checks passed" from "structure invalid" - and says so when the tofu
 *   pass was SKIPPED instead of implying it ran.
 *
 * Accessibility: the card is an <article> with a real heading, every control carries
 * an aria-label naming the design it acts on, and the levers disclosure announces its
 * expanded state.
 */
import React, { useId, useState } from 'react';
import { AlertTriangle, CheckCircle2, ChevronDown, ChevronRight, Coins, ShieldCheck } from 'lucide-react';
import clsx from 'clsx';
import Spinner from '../ui/Spinner';
import type { ArchitectOption, CostLever } from '../services/architectService';

// ---------------------------------------------------------------------------
// Shared presentation helpers (exported so the compare table speaks the same dialect)
// ---------------------------------------------------------------------------

/** Wire money arrives as number OR fixed-precision string; null stays null. */
export const toAmount = (value: unknown): number | null => {
  if (typeof value === 'boolean' || value === null || value === undefined || value === '') return null;
  const num = typeof value === 'number' ? value : Number(String(value));
  return Number.isFinite(num) ? num : null;
};

const usdFormatter = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

/** `$1,234.56` - or `null` when the amount is genuinely unknowable. */
export const formatUsd = (value: unknown): string | null => {
  const amount = toAmount(value);
  return amount === null ? null : usdFormatter.format(amount);
};

export type BadgeTone = 'cheapest' | 'resilience' | 'velocity' | 'operations' | 'match' | 'neutral';

/** Colour + wording per advertised trade-off (order matters: first rule wins). */
const BADGE_RULES: Array<{ tone: BadgeTone; pattern: RegExp }> = [
  { tone: 'cheapest', pattern: /cheapest|lowest[- ]?cost|least[- ]?expensive|budget|cost[- ]optimi[sz]/ },
  { tone: 'resilience', pattern: /resilien|fault[- ]toleran|multi[- ]?az|availab|durab/ },
  { tone: 'velocity', pattern: /fast|quicke?|rapid|speed|delivery|time[- ]to[- ]market/ },
  { tone: 'operations', pattern: /\bops\b|lowest[- ]ops|operat|maintenance|managed|hands[- ]off/ },
  { tone: 'match', pattern: /best[- ]?match|recommend|close(?:st)?[- ]?fit|top[- ]pick/ },
];

export const classifyBadge = (label: string): BadgeTone => {
  const needle = String(label || '').toLowerCase();
  for (const rule of BADGE_RULES) {
    if (rule.pattern.test(needle)) return rule.tone;
  }
  return 'neutral';
};

export const BADGE_CHIP: Record<BadgeTone, string> = {
  cheapest: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-900',
  resilience: 'bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-900',
  velocity: 'bg-purple-50 text-purple-700 border-purple-200 dark:bg-purple-950/40 dark:text-purple-300 dark:border-purple-900',
  operations: 'bg-teal-50 text-teal-700 border-teal-200 dark:bg-teal-950/40 dark:text-teal-300 dark:border-teal-900',
  // Best match earns a ring: it is a recommendation, not merely another attribute.
  match: 'bg-amber-50 text-amber-800 border-amber-300 ring-1 ring-amber-400 dark:bg-amber-950/40 dark:text-amber-300',
  neutral: 'bg-slate-50 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
};

export interface CostDriver {
  label: string;
  amount: number;
  /** Share of the summed driver amounts, 0..1. */
  share: number;
}

const DRIVER_ROW_KEYS = ['rows', 'drivers', 'lines', 'entries'];

/**
 * Flatten whatever `cost_breakdown` shape arrived into comparable drivers.
 * Supports the pricing-service `{spec, quote}` document, an explicit row list, and
 * a bare `{driver: amount}` map. Anything unusable yields `[]` (no invented bars).
 */
export const extractCostDrivers = (option: ArchitectOption): CostDriver[] => {
  const breakdown = option?.cost_breakdown as Record<string, unknown> | null | undefined;
  if (!breakdown || typeof breakdown !== 'object') return [];

  const raw: Array<{ label: string; amount: number | null }> = [];
  let handled = false;

  for (const key of DRIVER_ROW_KEYS) {
    const list = breakdown[key];
    if (!Array.isArray(list)) continue;
    handled = true;
    list.forEach((entry) => {
      const row = (entry || {}) as Record<string, unknown>;
      const label =
        (typeof row.address === 'string' && row.address) ||
        (typeof row.resource_type === 'string' && row.resource_type) ||
        (typeof row.driver === 'string' && row.driver) ||
        (typeof row.label === 'string' && row.label) ||
        'driver';
      const amount = toAmount(row.amount ?? row.monthly_usd ?? row.usd);
      raw.push({ label, amount });
    });
  }

  if (!handled && breakdown.quote && typeof breakdown.quote === 'object') {
    handled = true;
    const quote = breakdown.quote as Record<string, unknown>;
    const spec = (breakdown.spec || {}) as Record<string, unknown>;
    const label =
      (typeof spec.service === 'string' && spec.service) ||
      (typeof spec.resource_type === 'string' && spec.resource_type) ||
      (typeof spec.usage_type === 'string' && spec.usage_type) ||
      'quoted resources';
    raw.push({ label, amount: toAmount(quote.monthly_usd) });
  }

  if (!handled) {
    Object.entries(breakdown).forEach(([key, value]) => {
      if (value === null || typeof value === 'object') return;
      raw.push({ label: key.replace(/_/g, ' '), amount: toAmount(value) });
    });
  }

  const usable = raw.filter((row): row is { label: string; amount: number } => row.amount !== null && row.amount > 0);
  const total = usable.reduce((sum, row) => sum + row.amount, 0);
  if (!usable.length || total <= 0) return [];

  return usable
    .map((row) => ({ label: row.label, amount: row.amount, share: row.amount / total }))
    .sort((left, right) => right.amount - left.amount);
};

/** Did the structural validator explicitly SKIP the tofu pass? Say so, plainly. */
export const tofuSkipped = (option: ArchitectOption): boolean => {
  const haystack = [
    ...(option.validation?.checks || []),
    ...(option.validation?.problems || []),
    option.note || '',
  ]
    .join(' ')
    .toLowerCase();
  return /tofu|opentofu|open-tofu/.test(haystack) && /(skip|not run|deferred|unavailable)/.test(haystack);
};

const CONFIDENCE_CHIP: Record<string, string> = {
  high: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300',
  medium: 'bg-sky-50 text-sky-700 border-sky-200 dark:bg-sky-950/40 dark:text-sky-300',
  low: 'bg-amber-50 text-amber-800 border-amber-200 dark:bg-amber-950/40 dark:text-amber-300',
};

// ---------------------------------------------------------------------------
// Card
// ---------------------------------------------------------------------------

export interface ArchitectOptionCardProps {
  option: ArchitectOption;
  /** Resolved by the stage from the proposal/option/cost-breakdown. */
  pricesAsOf?: string | null;
  selected?: boolean;
  /** Another selection is in flight somewhere else on the board. */
  disabled?: boolean;
  /** This very card's selection is being posted. */
  selecting?: boolean;
  onSelect?: (option: ArchitectOption) => void;
}

const LeverRow: React.FC<{ lever: CostLever }> = ({ lever }) => {
  const savings = formatUsd(lever?.estimated_savings_usd_monthly);
  return (
    <li className="flex flex-col gap-0.5 py-1.5 border-b border-slate-100 last:border-b-0 dark:border-slate-700/60">
      <span className="text-xs font-semibold text-slate-700 dark:text-slate-200">
        {lever?.title || lever?.id || 'Unnamed lever'}
      </span>
      <span className="text-xs font-mono text-emerald-600 dark:text-emerald-400">
        {savings ? `saves ${savings}/mo` : 'saving not quantified'}
      </span>
      {lever?.basis ? (
        <span className="text-xs text-slate-500 dark:text-slate-400">{lever.basis}</span>
      ) : null}
    </li>
  );
};

export const ArchitectOptionCard: React.FC<ArchitectOptionCardProps> = ({
  option,
  pricesAsOf = null,
  selected = false,
  disabled = false,
  selecting = false,
  onSelect,
}) => {
  const headingId = useId();
  const leversId = useId();
  const [leversOpen, setLeversOpen] = useState(false);

  const monthly = formatUsd(option?.est_monthly_usd);
  const annual = formatUsd(option?.est_annual_usd);
  const levers = Array.isArray(option?.levers) ? option.levers : [];
  const drivers = extractCostDrivers(option);
  const problems = option?.validation?.problems || [];
  const valid = option?.validation?.valid === true;
  const skippedTofu = tofuSkipped(option);
  const stamp = pricesAsOf || option?.prices_as_of || null;
  const confidence = String(option?.confidence || 'low').toLowerCase();
  const confidenceClass = CONFIDENCE_CHIP[confidence] || CONFIDENCE_CHIP.low;

  return (
    <article
      data-testid="architect-option-card"
      data-option-id={option?.id}
      aria-labelledby={headingId}
      className={clsx(
        'flex flex-col gap-3 rounded-2xl border bg-white p-4 text-left shadow-sm transition dark:bg-slate-800',
        selected
          ? 'border-emerald-400 ring-2 ring-emerald-400 dark:border-emerald-500'
          : 'border-slate-200 dark:border-slate-700'
      )}
    >
      <header className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="truncate text-xs font-mono uppercase tracking-wide text-slate-600 dark:text-slate-400">
            {option?.recipe_slug || 'unknown-recipe'} · {option?.variant_key || 'unknown-variant'}
          </p>
          <h3
            id={headingId}
            className="mt-0.5 text-sm font-bold text-slate-900 dark:text-slate-50"
          >
            {option?.title || 'Untitled design'}
          </h3>
        </div>
        {selected ? (
          <span
            data-testid="selected-chip"
            className="shrink-0 rounded-full border border-emerald-300 bg-emerald-50 px-2 py-0.5 text-xs font-bold uppercase tracking-wide text-emerald-700 dark:border-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300"
          >
            Selected
          </span>
        ) : null}
      </header>

      {option?.badges?.length ? (
        <ul className="flex flex-wrap gap-1.5" aria-label={`Trade-offs advertised by ${option.title}`}>
          {option.badges.map((badge) => {
            const tone = classifyBadge(badge);
            return (
              <li
                key={`${option.id}-${badge}`}
                data-testid="option-badge"
                data-tone={tone}
                className={clsx(
                  'rounded-full border px-2 py-0.5 text-xs font-semibold',
                  BADGE_CHIP[tone]
                )}
              >
                {badge}
              </li>
            );
          })}
        </ul>
      ) : null}

      {/* ---- Price block: never implies $0 when the answer is "we don't know" ---- */}
      <div className="rounded-xl border border-slate-100 bg-slate-50/60 p-3 dark:border-slate-700 dark:bg-slate-900/30">
        {monthly === null ? (
          <p data-testid="option-unpriced" className="text-xs font-semibold text-amber-700 dark:text-amber-300">
            unpriced — fail-closed
          </p>
        ) : (
          <dl className="flex flex-wrap items-baseline gap-x-4 gap-y-1">
            <div className="flex items-baseline gap-1.5">
              <dt className="text-xs font-bold uppercase tracking-wide text-slate-600 dark:text-slate-400">Monthly</dt>
              <dd data-testid="option-monthly" className="font-mono text-base font-black text-slate-800 dark:text-slate-100">
                {monthly}
              </dd>
            </div>
            <div className="flex items-baseline gap-1.5">
              <dt className="text-xs font-bold uppercase tracking-wide text-slate-600 dark:text-slate-400">Annual</dt>
              <dd data-testid="option-annual" className="font-mono text-sm font-bold text-slate-700 dark:text-slate-200">
                {annual || '—'}
              </dd>
            </div>
          </dl>
        )}

        <div className="mt-2 flex flex-wrap items-center gap-1.5">
          <span
            data-testid="option-confidence"
            className={clsx('rounded-full border px-2 py-0.5 text-xs font-semibold', confidenceClass)}
          >
            confidence: {confidence}
          </span>
          {stamp ? (
            <span
              data-testid="prices-as-of"
              className="rounded-full border border-slate-200 bg-white px-2 py-0.5 text-xs font-mono text-slate-500 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400"
            >
              prices as of {stamp}
            </span>
          ) : null}
        </div>

        {option?.note ? (
          <p className="mt-2 text-xs italic text-slate-500 dark:text-slate-400">{option.note}</p>
        ) : null}
      </div>

      {/* ---- Validation dot ---- */}
      <p
        data-testid="option-validation"
        className={clsx(
          'flex items-center gap-1.5 text-xs font-semibold',
          valid ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'
        )}
      >
        {valid ? (
          <>
            <span aria-hidden="true" className="h-2 w-2 rounded-full bg-emerald-500" />
            Structural checks passed
          </>
        ) : (
          <>
            <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
            Structure invalid{problems.length ? ` — ${problems.length} problem(s)` : ''}
          </>
        )}
        {skippedTofu ? (
          <span className="ml-1 rounded-full border border-slate-200 px-1.5 py-0.5 text-xs font-medium text-slate-500 dark:border-slate-700 dark:text-slate-400">
            tofu validation skipped
          </span>
        ) : null}
      </p>

      {/* ---- Saving levers (collapsible) ---- */}
      {levers.length ? (
        <div>
          <button
            type="button"
            onClick={() => setLeversOpen((open) => !open)}
            aria-expanded={leversOpen}
            aria-controls={leversId}
            aria-label={`${leversOpen ? 'Hide' : 'Show'} cost-saving levers for ${option.title}`}
            data-testid="toggle-levers"
            className="flex items-center gap-1 text-xs font-bold uppercase tracking-wide text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200"
          >
            {leversOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            Levers ({levers.length})
          </button>
          {leversOpen ? (
            <ul id={leversId} data-testid="option-levers" className="mt-1.5 pl-1">
              {levers.map((lever, index) => (
                <LeverRow key={`${option.id}-lever-${index}`} lever={lever} />
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}

      {/* ---- Cost-driver mini bars ---- */}
      {drivers.length ? (
        <div data-testid="cost-drivers" className="space-y-1.5">
          <p className="flex items-center gap-1.5 text-xs font-bold uppercase tracking-wide text-slate-600 dark:text-slate-400">
            <Coins className="h-3 w-3" aria-hidden="true" />
            Cost drivers
          </p>
          {drivers.map((driver) => (
            <div key={`${option.id}-driver-${driver.label}`} data-testid="cost-driver" data-share={driver.share.toFixed(4)}>
              <div className="flex items-center justify-between text-xs text-slate-600 dark:text-slate-300">
                <span className="truncate">{driver.label}</span>
                <span className="font-mono">
                  {formatUsd(driver.amount)} · {Math.round(driver.share * 100)}%
                </span>
              </div>
              <div className="mt-0.5 h-1.5 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-700">
                <div
                  className="h-full rounded-full bg-brand-primary"
                  style={{ width: `${Math.max(2, Math.round(driver.share * 100))}%` }}
                />
              </div>
            </div>
          ))}
        </div>
      ) : null}

      <footer className="mt-auto flex items-center justify-between gap-2 pt-1">
        <button
          type="button"
          onClick={() => onSelect?.(option)}
          disabled={disabled || selecting || selected}
          aria-label={selected ? `${option.title} is the selected design` : `Select this design: ${option.title}`}
          data-testid="select-design-button"
          className={clsx(
            'inline-flex items-center gap-2 rounded-lg px-3 py-2 text-xs font-bold transition',
            selected
              ? 'cursor-default border border-emerald-300 bg-emerald-50 text-emerald-700 dark:border-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300'
              : 'bg-brand-primary text-white hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-50'
          )}
        >
          {selecting ? <Spinner size="xs" /> : <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />}
          {selected ? 'Selected' : 'Select this design'}
        </button>
        {option?.files_count ? (
          <span className="flex items-center gap-1 text-xs font-mono text-slate-500 dark:text-slate-400">
            <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
            {option.files_count} file(s)
          </span>
        ) : null}
      </footer>
    </article>
  );
};

export default ArchitectOptionCard;
