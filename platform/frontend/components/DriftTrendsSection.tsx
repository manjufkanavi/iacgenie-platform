// SPDX-License-Identifier: MPL-2.0
/**
 * Drift trends section (kanban t_9c9d8175) — the scans ledger, read as a trend.
 *
 * No chart library exists in this frontend and adding one for two div-based
 * visualisations is out of scope; this mirrors the page's heat-strip idiom
 * exactly: proportional-width Tailwind flex divs, one row per day.
 *
 * WHAT IS SHOWN
 * -------------
 * - Per-day stacked bars for the last <=14 UTC days (newest first). Bucketing
 *   uses `started_at.slice(0, 10)` — a UTC calendar day, deterministic across
 *   viewer timezones (the axis is labelled "day (UTC)" so nobody re-reads it
 *   as local time). Per classification: in_sync / drift_detected / failed /
 *   other (NULL classification = a scan that has not reported yet).
 * - Bar widths are relative to the DAY'S OWN total, not to the busiest day:
 *   the question a trend answers here is "what SHAPE was each day", and a
 *   global scale would render quiet days as invisible slivers. The per-row
 *   "N scans" count carries absolute volume.
 * - Recent-scans table: the first 25 rows of the fetched window (the server
 *   already sorts newest-first) with an honest caption about truncation.
 *
 * HONESTY RULES: loading / error / empty are three different pictures; nulls
 * (exit code, duration while running, classification) render "—", never 0.
 */
import React, { useCallback, useEffect, useState } from 'react';
import { RefreshCw, TrendingUp } from 'lucide-react';

import Button from '../ui/Button';
import Card from '../ui/Card';
import { Skeleton } from '../ui/Skeleton';
import { driftService } from '../services/driftService';
import type { DriftScanRecord } from '../services/driftService';

/** Local copy of the page idiom — deliberately NOT refactored out of the page. */
const localizeMoment = (iso: string | null | undefined): string => {
  if (!iso) return '\u2014';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  return moment.toLocaleString();
};

const dash = (value: string | number | null | undefined): string =>
  value === null || value === undefined ? '\u2014' : String(value);

/** Closed bucket vocabulary; NULL classification lands in `other`. */
const CLASSIFICATIONS = ['in_sync', 'drift_detected', 'failed', 'other'] as const;
type ClassificationBucket = (typeof CLASSIFICATIONS)[number];

const classificationColors: Record<ClassificationBucket, string> = {
  in_sync: 'bg-emerald-500',
  drift_detected: 'bg-orange-500',
  failed: 'bg-red-500',
  other: 'bg-slate-400',
};

const bucketOf = (classification: string | null): ClassificationBucket =>
  classification === 'in_sync' ||
  classification === 'drift_detected' ||
  classification === 'failed'
    ? classification
    : 'other';

interface DayCounts {
  day: string;
  total: number;
  counts: Record<ClassificationBucket, number>;
}

/** Group scans by UTC day; keep the most recent 14 distinct days, newest first. */
const buildDayBars = (scans: DriftScanRecord[]): DayCounts[] => {
  const byDay = new Map<string, DayCounts>();
  scans.forEach((scan) => {
    const day = (scan.started_at ?? '').slice(0, 10);
    if (!day) return;
    let entry = byDay.get(day);
    if (!entry) {
      entry = {
        day,
        total: 0,
        counts: { in_sync: 0, drift_detected: 0, failed: 0, other: 0 },
      };
      byDay.set(day, entry);
    }
    entry.total += 1;
    entry.counts[bucketOf(scan.classification)] += 1;
  });
  return [...byDay.values()].sort((a, b) => b.day.localeCompare(a.day)).slice(0, 14);
};

const statusPillClasses = (status: string): string => {
  switch (status) {
    case 'completed':
      return 'bg-emerald-100 text-emerald-800 border-emerald-200';
    case 'failed':
      return 'bg-red-100 text-red-800 border-red-200';
    default:
      return 'bg-slate-100 text-slate-700 border-slate-200';
  }
};

type LoadState = 'loading' | 'ready' | 'error';

const SCAN_WINDOW_LIMIT = 200;
const RECENT_TABLE_ROWS = 25;

interface DriftTrendsSectionProps {
  /** Scope the trends to one project; undefined = every project visible. */
  projectId?: string;
}

const DriftTrendsSection: React.FC<DriftTrendsSectionProps> = ({ projectId }) => {
  const [loadState, setLoadState] = useState<LoadState>('loading');
  const [loadError, setLoadError] = useState('');
  const [scans, setScans] = useState<DriftScanRecord[]>([]);
  const [total, setTotal] = useState(0);

  const load = useCallback(async () => {
    setLoadState('loading');
    setLoadError('');
    try {
      const page = await driftService.listScans({
        project_id: projectId || undefined,
        limit: SCAN_WINDOW_LIMIT,
      });
      setScans(page.items ?? []);
      setTotal(page.total ?? 0);
      setLoadState('ready');
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : 'unknown error');
      setLoadState('error');
    }
  }, [projectId]);

  useEffect(() => {
    void load();
  }, [load]);

  const dayBars = buildDayBars(scans);
  const recent = scans.slice(0, RECENT_TABLE_ROWS);

  return (
    <Card data-testid="drift-trends-section">
      <div className="flex flex-wrap items-start justify-between gap-3 mb-4">
        <div>
          <h2 className="text-base font-semibold text-slate-900 dark:text-slate-50 flex items-center gap-2">
            <TrendingUp className="h-4 w-4 text-brand-primary" aria-hidden="true" />
            Drift trends
          </h2>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-1">
            Scan outcomes by day (UTC), last 14 days.
          </p>
        </div>
        <Button
          variant="secondary"
          size="sm"
          data-testid="trends-refresh"
          onClick={() => void load()}
        >
          <RefreshCw className="mr-2 h-4 w-4" />
          Refresh
        </Button>
      </div>

      {loadState === 'loading' ? (
        <div className="space-y-3" data-testid="trends-loading" role="status">
          <Skeleton className="h-5 w-full" />
          <Skeleton className="h-5 w-2/3" />
          <Skeleton className="h-5 w-1/2" />
        </div>
      ) : loadState === 'error' ? (
        <div className="space-y-3" data-testid="trends-error" role="alert">
          <p className="text-sm font-semibold text-red-600 dark:text-red-400">
            Couldn&apos;t load the drift scans ({loadError}).
          </p>
          <Button variant="secondary" size="sm" onClick={() => void load()}>
            Retry
          </Button>
        </div>
      ) : scans.length === 0 ? (
        <p
          className="rounded-lg border border-dashed border-slate-300 px-4 py-6 text-center text-sm text-slate-500 dark:border-slate-600 dark:text-slate-400"
          data-testid="trends-empty"
        >
          No drift scans recorded for this scope yet.
        </p>
      ) : (
        <div className="space-y-4">
          {/* Stacked per-day bars — heat-strip idiom, widths share-of-day. */}
          <div className="space-y-1.5" data-testid="trends-bars">
            {dayBars.map((bar) => (
              <div
                key={bar.day}
                className="flex items-center gap-3"
                data-testid={`trends-bar-${bar.day}`}
              >
                <span className="w-24 shrink-0 font-mono text-xs text-slate-500 dark:text-slate-400">
                  {bar.day}
                </span>
                <div className="flex h-2 flex-1 rounded-full overflow-hidden bg-slate-200 dark:bg-slate-700">
                  {CLASSIFICATIONS.map((bucket) =>
                    bar.counts[bucket] > 0 ? (
                      <div
                        key={bucket}
                        data-testid={`trends-segment-${bar.day}-${bucket}`}
                        className={classificationColors[bucket]}
                        style={{ width: `${(bar.counts[bucket] / Math.max(1, bar.total)) * 100}%` }}
                      />
                    ) : null,
                  )}
                </div>
                <span className="w-16 shrink-0 text-right text-xs tabular-nums text-slate-500 dark:text-slate-400">
                  {bar.total} scan{bar.total === 1 ? '' : 's'}
                </span>
              </div>
            ))}
            <div className="flex flex-wrap gap-3 pt-1">
              {CLASSIFICATIONS.map((bucket) => (
                <span
                  key={bucket}
                  data-testid={`trends-legend-${bucket}`}
                  className="inline-flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400"
                >
                  <span
                    aria-hidden="true"
                    className={`h-2 w-2 rounded-full ${classificationColors[bucket]}`}
                  />
                  {bucket === 'other' ? 'unreported' : bucket}
                </span>
              ))}
            </div>
          </div>

          {/* Recent scans — first 25 of the fetched window; caption admits truncation. */}
          <div className="space-y-2">
            <table className="w-full text-sm" data-testid="trends-table">
              <thead>
                <tr className="text-left text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">
                  <th className="py-1.5 pr-3 font-medium">Started</th>
                  <th className="py-1.5 pr-3 font-medium">Workspace</th>
                  <th className="py-1.5 pr-3 font-medium">Layer / Tool</th>
                  <th className="py-1.5 pr-3 font-medium">Status</th>
                  <th className="py-1.5 pr-3 font-medium">Classification</th>
                  <th className="py-1.5 pr-3 font-medium">Exit code</th>
                  <th className="py-1.5 font-medium">Duration</th>
                </tr>
              </thead>
              <tbody>
                {recent.map((scan) => (
                  <tr
                    key={scan.id}
                    data-testid={`trends-row-${scan.id}`}
                    className="border-t border-slate-200 dark:border-slate-700"
                  >
                    <td className="py-2 pr-3 whitespace-nowrap text-slate-700 dark:text-slate-300">
                      {localizeMoment(scan.started_at)}
                    </td>
                    <td className="py-2 pr-3 font-mono text-xs text-slate-700 dark:text-slate-300">
                      {scan.workspace_id}
                    </td>
                    <td className="py-2 pr-3 text-slate-700 dark:text-slate-300">
                      {scan.layer} / {scan.tool}
                    </td>
                    <td className="py-2 pr-3">
                      <span
                        className={`px-2 py-0.5 rounded-full border text-xs font-semibold capitalize ${statusPillClasses(
                          scan.status,
                        )}`}
                      >
                        {scan.status}
                      </span>
                    </td>
                    <td className="py-2 pr-3 text-slate-700 dark:text-slate-300">
                      {dash(scan.classification)}
                    </td>
                    <td className="py-2 pr-3 tabular-nums text-slate-700 dark:text-slate-300">
                      {dash(scan.exit_code)}
                    </td>
                    <td className="py-2 tabular-nums text-slate-700 dark:text-slate-300">
                      {scan.finished_at
                        ? `${Math.max(
                            0,
                            Math.round(
                              (new Date(scan.finished_at).getTime() -
                                new Date(scan.started_at).getTime()) /
                                1000,
                            ),
                          )}s`
                        : '\u2014'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            <p
              className="text-xs text-slate-400 dark:text-slate-500"
              data-testid="trends-caption"
            >
              Showing {recent.length} of {total} scans in the fetched window (limit{' '}
              {SCAN_WINDOW_LIMIT}).
            </p>
          </div>
        </div>
      )}
    </Card>
  );
};

export default DriftTrendsSection;
