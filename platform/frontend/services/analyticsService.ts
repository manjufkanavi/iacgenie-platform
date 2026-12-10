// SPDX-License-Identifier: MPL-2.0
/**
 * Usage-analytics data access (EVOLUTION-PLAN §5 U1.12).
 *
 * Three honesty rules baked in here:
 *
 *  1. NO HARDCODED CALENDAR. The page used to ship `2026-03-01 … 2026-03-31`
 *     literals, so every fresh install looked like March 2026 forever. Windows
 *     are now DERIVED from "now": the default is the rolling 30 days ending
 *     today (today-29 … today), and 7d/90d are the same arithmetic.
 *  2. AN EMPTY DAY IS NOT AN ERROR. `isEmptyAnalytics` tells "nothing recorded
 *     yet" apart from "the service answered badly"; the former gets guidance,
 *     the latter gets an error card with a Retry that really retries.
 *  3. LOCALE-SAFE TIME. Timestamps reach the screen through `Intl` formatters
 *     with an explicit fallback — never a raw epoch/ISO slug pasted into a
 *     column that readers interpret as an id.
 */

import { API_BASE } from '../apiBase';

export type AnalyticsRangePreset = '7d' | '30d' | '90d';
export type AnalyticsRange = AnalyticsRangePreset | 'custom';

export interface AnalyticsPreset {
  value: AnalyticsRangePreset;
  label: string;
  days: number;
}

/** Presets offered by the date-range control (plus `custom`). */
export const ANALYTICS_PRESETS: readonly AnalyticsPreset[] = [
  { value: '7d', label: 'Last 7 days', days: 7 },
  { value: '30d', label: 'Last 30 days', days: 30 },
  { value: '90d', label: 'Last 90 days', days: 90 },
] as const;

/** Rolling thirty days — the default window, derived at runtime. */
export const DEFAULT_ANALYTICS_RANGE: AnalyticsRangePreset = '30d';
export const DEFAULT_ANALYTICS_DAYS = 30;

export interface DateWindow {
  /** Inclusive lower bound, `YYYY-MM-DD`. */
  startDate: string;
  /** Inclusive upper bound, `YYYY-MM-DD`. */
  endDate: string;
}

export interface UsageMetrics {
  totalGenerations: number;
  totalDeployments: number;
  successRate: number;
}

export interface CostMetrics {
  currentMonthCost: number;
  projectedEndOfMonthCost: number;
  savingsVsLastMonth: number;
}

export interface TimeSeriesPoint {
  date: string;
  count: number;
}

export interface ModelPerformanceRow {
  modelName: string;
  provider: string;
  successRate: number;
  /** Requests served by this model inside the window (0 when unknown). */
  usageCount: number;
}

export interface CloudProviderSlice {
  provider: string;
  percentage: number;
  /** Spend attributed to the provider (0 when unknown). */
  cost: number;
}

export interface UsageAnalyticsPayload {
  usageMetrics: UsageMetrics;
  costMetrics: CostMetrics;
  generationsOverTime: TimeSeriesPoint[];
  deploymentsOverTime: TimeSeriesPoint[];
  modelPerformance: ModelPerformanceRow[];
  cloudProviderDistribution: CloudProviderSlice[];
}

/** Everything zeroed/emptied — the shape of "you have not made any data yet". */
export const EMPTY_ANALYTICS_PAYLOAD: UsageAnalyticsPayload = {
  usageMetrics: { totalGenerations: 0, totalDeployments: 0, successRate: 0 },
  costMetrics: { currentMonthCost: 0, projectedEndOfMonthCost: 0, savingsVsLastMonth: 0 },
  generationsOverTime: [],
  deploymentsOverTime: [],
  modelPerformance: [],
  cloudProviderDistribution: [],
};

/** Local-calendar `YYYY-MM-DD` (never shifts a day because of UTC). */
export function toDateKey(date: Date): string {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

export function shiftDays(date: Date, days: number): Date {
  const shifted = new Date(date.getTime());
  shifted.setDate(shifted.getDate() + days);
  return shifted;
}

/**
 * The rolling window ending TODAY: `days` calendar days including today, i.e.
 * `today-(days-1) … today`. Passing `now` keeps this pure and testable.
 */
export function rollingWindow(days: number, now: Date = new Date()): DateWindow {
  const safeDays = Math.max(1, Math.floor(days));
  const end = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const start = shiftDays(end, -(safeDays - 1));
  return { startDate: toDateKey(start), endDate: toDateKey(end) };
}

/** Resolve whatever the selector holds into a concrete inclusive window. */
export function resolveAnalyticsWindow(
  range: AnalyticsRange = DEFAULT_ANALYTICS_RANGE,
  custom?: Partial<DateWindow>,
  now: Date = new Date(),
): DateWindow {
  if (range === 'custom') {
    const fallback = rollingWindow(DEFAULT_ANALYTICS_DAYS, now);
    return {
      startDate: custom?.startDate || fallback.startDate,
      endDate: custom?.endDate || fallback.endDate,
    };
  }
  const preset = ANALYTICS_PRESETS.find((entry) => entry.value === range);
  return rollingWindow(preset?.days ?? DEFAULT_ANALYTICS_DAYS, now);
}

/** Human caption for the active window, e.g. "Dec 1 – Dec 30, 2026". */
export function describeWindow(window: DateWindow, locale?: string): string {
  const formatter = safeFormatter(locale, { month: 'short', day: 'numeric', year: 'numeric' });
  const start = parseDateKey(window.startDate);
  const end = parseDateKey(window.endDate);
  if (!start || !end) return `${window.startDate} – ${window.endDate}`;
  return `${formatter.format(start)} – ${formatter.format(end)}`;
}

function parseDateKey(key: string): Date | null {
  const matched = /^(\d{4})-(\d{2})-(\d{2})$/.exec(key ?? '');
  if (!matched) return null;
  const [, year, month, day] = matched;
  const date = new Date(Number(year), Number(month) - 1, Number(day));
  return Number.isNaN(date.getTime()) ? null : date;
}

function safeFormatter(locale: string | undefined, options: Intl.DateTimeFormatOptions): Intl.DateTimeFormat {
  try {
    return new Intl.DateTimeFormat(locale, options);
  } catch {
    return new Intl.DateTimeFormat(undefined, options);
  }
}

/** Locale-safe day label for chart axes ("Mar 4"), never a slashed blob. */
export function formatAxisDay(value: string, locale?: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return safeFormatter(locale, { month: 'short', day: 'numeric' }).format(parsed);
}

/** Locale-safe absolute timestamp for tables/tooltips. */
export function formatTimestamp(value: string, locale?: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return safeFormatter(locale, { dateStyle: 'medium', timeStyle: 'short' }).format(parsed);
}

/** True when the payload carries no activity whatsoever. */
export function isEmptyAnalytics(payload?: Partial<UsageAnalyticsPayload> | null): boolean {
  if (!payload) return true;
  const metrics = payload.usageMetrics;
  const totalsZero =
    !metrics ||
    (metrics.totalGenerations ?? 0) === 0 &&
      (metrics.totalDeployments ?? 0) === 0 &&
      (metrics.successRate ?? 0) === 0;
  const seriesEmpty =
    (payload.generationsOverTime?.length ?? 0) === 0 &&
    (payload.deploymentsOverTime?.length ?? 0) === 0 &&
    (payload.modelPerformance?.length ?? 0) === 0 &&
    (payload.cloudProviderDistribution?.length ?? 0) === 0;
  return totalsZero && seriesEmpty;
}

export interface FetchAnalyticsOptions {
  projectId: string;
  range?: AnalyticsRange;
  /** Only honoured for `range === 'custom'`. */
  window?: DateWindow;
  signal?: AbortSignal;
}

/**
 * Load the analytics bundle for one project. THROWS on transport/HTTP failure —
 * callers must not swallow it into an empty-looking chart.
 */
export async function fetchUsageAnalytics({
  projectId,
  range = DEFAULT_ANALYTICS_RANGE,
  window: customWindow,
  signal,
}: FetchAnalyticsOptions): Promise<UsageAnalyticsPayload> {
  if (!projectId) throw new Error('No project selected.');

  const resolved = resolveAnalyticsWindow(range, customWindow);
  const params = new URLSearchParams({ range, start: resolved.startDate, end: resolved.endDate });
  const response = await fetch(`${API_BASE}/api/metrics/${encodeURIComponent(projectId)}?${params.toString()}`, {
    headers: {
      Accept: 'application/json',
      ...(localStorage.getItem('iacgenie_token') ? { Authorization: `Bearer ${localStorage.getItem('iacgenie_token')}` } : {}),
    },
    signal,
  });

  if (!response.ok) {
    throw new Error(`Analytics service responded with ${response.status} ${response.statusText}.`);
  }

  const body = await response.json().catch(() => null);
  const result = body?.result ?? body?.data ?? body;
  if (!result || typeof result !== 'object') {
    throw new Error('Analytics service returned an unreadable payload.');
  }

  return {
    usageMetrics: result.metrics ?? result.usageMetrics ?? EMPTY_ANALYTICS_PAYLOAD.usageMetrics,
    costMetrics: result.cost ?? result.costMetrics ?? EMPTY_ANALYTICS_PAYLOAD.costMetrics,
    generationsOverTime: Array.isArray(result.generationsOverTime) ? result.generationsOverTime : [],
    deploymentsOverTime: Array.isArray(result.deploymentsOverTime) ? result.deploymentsOverTime : [],
    // Numeric extras are defaulted so a sparse backend row never paints NaN%.
    modelPerformance: (Array.isArray(result.modelPerformance) ? result.modelPerformance : []).map(
      (row: ModelPerformanceRow) => ({ ...row, usageCount: Number(row?.usageCount ?? 0) }),
    ),
    cloudProviderDistribution: (
      Array.isArray(result.cloudProviderDistribution) ? result.cloudProviderDistribution : []
    ).map((slice: CloudProviderSlice) => ({ ...slice, cost: Number(slice?.cost ?? 0) })),
  };
}

export default fetchUsageAnalytics;
