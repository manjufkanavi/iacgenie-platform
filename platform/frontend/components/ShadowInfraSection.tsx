// SPDX-License-Identifier: MPL-2.0
/**
 * Shadow infrastructure section (kanban t_9c9d8175) — trigger + history for
 * the layer-B detector.
 *
 * Layer B reconciles the ACTUAL cloud inventory against declared IaC and
 * reports resources nobody declared ("shadow infra"). This section fires one
 * on-demand probe (`POST /api/drift/shadow-infra/scan`, 202) for a sandbox
 * name and lists what the workers have reported so far.
 *
 * HONESTY RULES
 * -------------
 * - The POST answers 202 QUEUED, not done: the snapshot row appears only when
 *   the worker reports. The toast says so and the history refreshes on a delay
 *   instead of fake-success polling.
 * - Counters are NULLABLE until the worker reports; nulls render "—",
 *   NEVER 0 — "not yet measured" and "measured zero" are different facts.
 * - Loading, error and empty are three different pictures.
 * - Only `workspace_id` is sent: labeling a scan with a guessed project_id is
 *   worse than leaving it unlabeled; regions/resource_types omitted => server
 *   defaults.
 */
import React, { useCallback, useEffect, useState } from 'react';
import toast from 'react-hot-toast';
import { RefreshCw, ScanLine } from 'lucide-react';

import Button from '../ui/Button';
import Card from '../ui/Card';
import { Skeleton } from '../ui/Skeleton';
import { driftService } from '../services/driftService';
import type { ShadowInfraSnapshot } from '../services/driftService';

/** Local copy of the page idiom — deliberately NOT refactored out of the page. */
const localizeMoment = (iso: string | null | undefined): string => {
  if (!iso) return '\u2014';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  return moment.toLocaleString();
};

/** Null counters must never masquerade as measured zeros. */
const counterOrDash = (value: number | null | undefined): string =>
  value === null || value === undefined ? '\u2014' : String(value);

const statusPillClasses = (status: string): string => {
  switch (status) {
    case 'completed':
      return 'bg-emerald-100 text-emerald-800 border-emerald-200';
    case 'failed':
      return 'bg-red-100 text-red-800 border-red-200';
    case 'running':
      return 'bg-amber-100 text-amber-800 border-amber-200';
    default:
      return 'bg-slate-100 text-slate-700 border-slate-200';
  }
};

type LoadState = 'loading' | 'ready' | 'error';

const ShadowInfraSection: React.FC = () => {
  const [workspaceInput, setWorkspaceInput] = useState('');
  const [loadState, setLoadState] = useState<LoadState>('loading');
  const [loadError, setLoadError] = useState('');
  const [snapshots, setSnapshots] = useState<ShadowInfraSnapshot[]>([]);
  const [total, setTotal] = useState(0);
  const [triggering, setTriggering] = useState(false);

  const loadHistory = useCallback(async () => {
    setLoadState('loading');
    setLoadError('');
    try {
      // NOTE the envelope key: this endpoint answers `snapshots`, NOT `items`.
      const page = await driftService.listShadowHistory({ limit: 50 });
      setSnapshots(page.snapshots ?? []);
      setTotal(page.total ?? 0);
      setLoadState('ready');
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : 'unknown error');
      setLoadState('error');
    }
  }, []);

  useEffect(() => {
    void loadHistory();
  }, [loadHistory]);

  const handleRun = async () => {
    const workspaceId = workspaceInput.trim();
    if (!workspaceId) {
      // Mirrors the page's handleRunScan: an empty box is a refusal, not a query.
      toast.error('Enter a workspace ID first — a shadow scan is scoped to one sandbox.');
      return;
    }
    setTriggering(true);
    try {
      const result = await driftService.triggerShadowScan({ workspace_id: workspaceId });
      toast.success(
        `Shadow scan queued (${result.snapshot_id.slice(0, 8)}\u2026) \u2014 history updates when the worker reports.`,
      );
      // The 202 mints the row NOW but the counters arrive later: refresh once,
      // delayed, rather than pretending the table is already up to date.
      window.setTimeout(() => void loadHistory(), 1500);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not queue the shadow scan.');
    } finally {
      setTriggering(false);
    }
  };

  return (
    <Card data-testid="shadow-infra-section">
      <div className="flex flex-wrap items-start justify-between gap-3 mb-4">
        <div>
          <h2 className="text-base font-semibold text-slate-900 dark:text-slate-50 flex items-center gap-2">
            <ScanLine className="h-4 w-4 text-brand-primary" aria-hidden="true" />
            Shadow infrastructure
          </h2>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-1">
            Layer B reconciles the live cloud inventory against declared IaC and reports
            resources nobody declared. Run an on-demand probe for one sandbox.
          </p>
        </div>
        <Button
          variant="secondary"
          size="sm"
          data-testid="shadow-refresh"
          onClick={() => void loadHistory()}
        >
          <RefreshCw className="mr-2 h-4 w-4" />
          Refresh
        </Button>
      </div>

      <div className="flex flex-wrap items-end gap-3 mb-4">
        <div className="flex-1 min-w-[200px]">
          <label
            htmlFor="shadow-workspace"
            className="block text-sm font-medium text-slate-700 dark:text-slate-300 mb-1.5"
          >
            Workspace ID
          </label>
          <input
            id="shadow-workspace"
            data-testid="shadow-workspace-input"
            value={workspaceInput}
            onChange={(event) => setWorkspaceInput(event.target.value)}
            placeholder="sandbox name (e.g. prod-network)"
            className="w-full bg-white border border-slate-300 rounded-lg py-2 px-3 text-slate-900 dark:text-slate-50 dark:bg-slate-800 dark:border-slate-600 focus:outline-none focus:ring-2 focus:ring-brand-primary sm:text-sm"
          />
        </div>
        <Button
          variant="primary"
          size="sm"
          data-testid="shadow-run-button"
          isLoading={triggering}
          onClick={() => void handleRun()}
        >
          Run shadow scan
        </Button>
      </div>

      {loadState === 'loading' ? (
        <div className="space-y-3" data-testid="shadow-loading" role="status">
          <Skeleton className="h-5 w-full" />
          <Skeleton className="h-5 w-2/3" />
          <Skeleton className="h-5 w-1/2" />
        </div>
      ) : loadState === 'error' ? (
        <div className="space-y-3" data-testid="shadow-error" role="alert">
          <p className="text-sm font-semibold text-red-600 dark:text-red-400">
            Couldn&apos;t load the shadow-infra history ({loadError}).
          </p>
          <Button variant="secondary" size="sm" onClick={() => void loadHistory()}>
            Retry
          </Button>
        </div>
      ) : snapshots.length === 0 ? (
        <p
          className="rounded-lg border border-dashed border-slate-300 px-4 py-6 text-center text-sm text-slate-500 dark:border-slate-600 dark:text-slate-400"
          data-testid="shadow-empty"
        >
          No shadow scans recorded yet.
        </p>
      ) : (
        <div className="space-y-2">
          <table className="w-full text-sm" data-testid="shadow-history-table">
            <thead>
              <tr className="text-left text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">
                <th className="py-1.5 pr-3 font-medium">Started</th>
                <th className="py-1.5 pr-3 font-medium">Workspace</th>
                <th className="py-1.5 pr-3 font-medium">Status</th>
                <th className="py-1.5 pr-3 font-medium">Total</th>
                <th className="py-1.5 pr-3 font-medium">Matched</th>
                <th className="py-1.5 pr-3 font-medium">Shadow</th>
                <th className="py-1.5 font-medium">Error detail</th>
              </tr>
            </thead>
            <tbody>
              {snapshots.map((snapshot) => (
                <tr
                  key={snapshot.id}
                  data-testid={`shadow-history-row-${snapshot.id}`}
                  className="border-t border-slate-200 dark:border-slate-700 align-top"
                >
                  <td className="py-2 pr-3 whitespace-nowrap text-slate-700 dark:text-slate-300">
                    {localizeMoment(snapshot.scan_started_at ?? snapshot.created_at)}
                  </td>
                  <td className="py-2 pr-3 font-mono text-xs text-slate-700 dark:text-slate-300">
                    {snapshot.workspace_id}
                  </td>
                  <td className="py-2 pr-3">
                    <span
                      className={`px-2 py-0.5 rounded-full border text-xs font-semibold capitalize ${statusPillClasses(
                        snapshot.status,
                      )}`}
                    >
                      {snapshot.status}
                    </span>
                  </td>
                  <td className="py-2 pr-3 tabular-nums text-slate-700 dark:text-slate-300">
                    {counterOrDash(snapshot.total_resources)}
                  </td>
                  <td className="py-2 pr-3 tabular-nums text-slate-700 dark:text-slate-300">
                    {counterOrDash(snapshot.matched_resources)}
                  </td>
                  <td className="py-2 pr-3 tabular-nums text-slate-700 dark:text-slate-300">
                    {counterOrDash(snapshot.shadow_resources)}
                  </td>
                  <td
                    className="py-2 max-w-[16rem] truncate text-xs text-slate-500 dark:text-slate-400"
                    title={snapshot.error_detail ?? undefined}
                  >
                    {snapshot.error_detail ?? '\u2014'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="text-xs text-slate-400 dark:text-slate-500" data-testid="shadow-caption">
            {total} scan(s)
          </p>
        </div>
      )}
    </Card>
  );
};

export default ShadowInfraSection;
