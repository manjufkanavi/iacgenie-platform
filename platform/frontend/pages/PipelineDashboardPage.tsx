// SPDX-License-Identifier: MPL-2.0
import React, { useEffect, useMemo, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import Card from '../ui/Card';
import Button from '../ui/Button';
import { ChevronLeft, ChevronRight, Play } from 'lucide-react';
import { motion } from 'framer-motion'; // P2-1 — shared-element run-row transitions
import GlossaryTooltip from '../components/GlossaryTooltip';
import toast from 'react-hot-toast';
import { workflowService as workflowService } from '../workflowService';
import type { PipelinePhase } from '../types';
import {
  DEFAULT_RUN_SORT_MODE,
  RUN_SORT_OPTIONS,
  bucketFromRunStatus,
  filterAndSortRuns,
  formatAbsoluteTimestamp,
  formatRelativeTimestamp,
  formatRunLabel,
  humanizeRunStatus,
  runDetailPath,
  runBucketChipClass,
  sanitizeIdDisplay,
  type RunBucket,
  type RunSortMode,
} from '../utils/runLabels';

/**
 * Runs board — EVOLUTION-PLAN §5 U1.8.
 *
 * Four honesty rules drive this screen:
 *  1. ROWS READ LIKE SENTENCES. Names come from `formatRunLabel` ("<subject> —
 *     <status> <DD Mon>") instead of raw ids or `toLocaleDateString()` output
 *     (the latter produced the infamous "Pipeline 09/12/2026", audit P0-3).
 *  2. A ROW GOES SOMEWHERE. Clicking (or pressing Enter on) a row opens
 *     `/pipelines/:id`, the route App.tsx actually registers.
 *  3. SEARCH / SORT / FILTER HAPPEN CLIENT-SIDE. `/api/workflow` validates
 *     `status` against the backend `SessionState` enum and answers 400 for the
 *     UI's lowercase vocabulary, and it ignores `search` altogether — so we ask
 *     for a page of sessions and narrow them here.
 *  4. RETRY IS DISABLED, NOT FAKE. There is no rerun endpoint in the API
 *     surface (`routers/pipeline.py` offers start/resume/stop/interrupt/approve/
 *     intervene — nothing that replays a finished session), so the button says
 *     exactly that instead of firing a doomed request.
 */

/**
 * P2-1 — one spring for every shared-element morph. The row carries this
 * layoutId; the run detail surface picks up the same id when it renders, so
 * opening a run feels like the row expanding into its detail view.
 */
export const RUN_SHARED_SPRING = { type: 'spring', stiffness: 300, damping: 30 } as const;

interface Pagination {
  page: number;
  totalPages: number;
  totalItems: number;
  itemsPerPage: number;
}

/** A run row as the table consumes it (superset of the API payload we care about). */
interface RunRow {
  id: string;
  name: string;
  prompt?: string;
  status: string;
  current_phase: PipelinePhase;
  created_at: string;
  updated_at: string;
}

const STATUS_CHIPS: ReadonlyArray<{ value: RunBucket | 'all'; label: string }> = [
  { value: 'all', label: 'All Runs' },
  { value: 'awaiting_human', label: 'Awaiting Review' },
  { value: 'running', label: 'Running' },
  { value: 'failed', label: 'Failed' },
  { value: 'completed', label: 'Completed' },
];

/**
 * Coarse progress estimate for an actively running session. The backend list
 * payload does not carry a 0–100 percentage, so we map the SessionState onto
 * the phase ladder and interpolate; anything that is genuinely executing but
 * not on the ladder still gets a visible (indeterminate-ish) midpoint bar.
 */
const ACTIVE_PHASE_LADDER: readonly string[] = [
  'CREATED', 'QUEUED', 'CLARIFY', 'PLANNING', 'CODING',
  'VALIDATING', 'TESTING', 'APPLYING', 'GIT_PUSH', 'CI_TRIGGER', 'CI_MONITOR',
];

function runningProgressPct(status: unknown): number {
  const normalised = String(status ?? '').trim().toUpperCase();
  const idx = ACTIVE_PHASE_LADDER.indexOf(normalised);
  if (idx < 0) return 50; // active execution, exact stage unknown → midpoint
  return Math.max(8, Math.round(((idx + 1) / ACTIVE_PHASE_LADDER.length) * 100));
}

/** Translates a `?status=` URL value (incl. legacy vocabulary) into a bucket. */
function bucketFromUrlParam(value: string | null): RunBucket | null {
  if (!value) return null;
  const normalised = value.trim().toLowerCase();
  if (!normalised || normalised === 'all') return null;
  if (normalised === 'awaiting_human' || normalised === 'needs-you') return 'awaiting_human';
  const bucket = bucketFromRunStatus(normalised);
  return bucket === 'unknown' ? null : bucket;
}

function sortModeFromUrlParam(value: string | null): RunSortMode {
  const match = RUN_SORT_OPTIONS.find((option) => option.value === value);
  return match ? match.value : DEFAULT_RUN_SORT_MODE;
}

/**
 * Capability probe for the per-row Retry. Today the API surface has NO replay
 * endpoint (`routers/pipeline.py` exposes start/resume/stop/interrupt/approve/
 * intervene — nothing that re-runs a finished session), so the button renders
 * disabled and says why. The moment a service grows `rerunSession`, the very
 * same button wakes up — no UI fork, no fake success.
 */
function rerunRunner(): ((sessionId: string) => Promise<unknown>) | null {
  const candidate = (workflowService as unknown as { rerunSession?: unknown }).rerunSession;
  return typeof candidate === 'function' ? (candidate as (sessionId: string) => Promise<unknown>) : null;
}

const PipelineDashboardPage: React.FC = () => {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();

  const [runs, setRuns] = useState<RunRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [pagination, setPagination] = useState<Pagination>({
    page: 1, totalPages: 1, totalItems: 0, itemsPerPage: 20,
  });

  // Client-side view state (seeded from the URL so dashboard tiles can deep-link).
  const [searchQuery, setSearchQuery] = useState(() => searchParams.get('q') ?? '');
  const [sortMode, setSortMode] = useState<RunSortMode>(() => sortModeFromUrlParam(searchParams.get('sort')));
  const [statusBucket, setStatusBucket] = useState<RunBucket | null>(() => bucketFromUrlParam(searchParams.get('status')));

  useEffect(() => {
    let cancelled = false;

    const loadRuns = async () => {
      setLoading(true);
      setError(null);
      try {
        // NOTE: intentionally NO `status` / `search` query params — see rule 3 above.
        const response = await workflowService.getPipelines({
          limit: pagination.itemsPerPage,
          offset: (pagination.page - 1) * pagination.itemsPerPage,
        });
        // Normalise the API payload: `sessions` must be an array, `total` a finite
        // number. Anything else (object, null, error envelope) degrades gracefully
        // instead of crashing the table render (historical 't.slice is not a function').
        const responseData: any = (response as any)?.data ?? {};
        const sessionsRaw = responseData.sessions;
        const sessions = Array.isArray(sessionsRaw) ? sessionsRaw : [];
        if (cancelled) return;
        setRuns(
          sessions.map((s: any) => ({
            id: String(s?.id ?? ''),
            name: s?.build_id || s?.prompt || String(s?.id ?? ''),
            prompt: s?.prompt,
            status: String(s?.status ?? ''),
            current_phase: 'workflow' as PipelinePhase,
            created_at: s?.created_at,
            updated_at: s?.updated_at,
          })) as RunRow[],
        );
        const totalNum = Number(responseData.total);
        const total = Number.isFinite(totalNum) ? totalNum : sessions.length;
        setPagination((prev) => ({
          ...prev,
          totalItems: total,
          totalPages: Math.max(1, Math.ceil(total / prev.itemsPerPage)),
        }));
      } catch (err: any) {
        if (!cancelled) setError(err?.message || 'Failed to load runs');
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    void loadRuns();
    return () => { cancelled = true; };
  }, [pagination.page, pagination.itemsPerPage]);

  const visibleRuns = useMemo(
    () => filterAndSortRuns(runs, { query: searchQuery, sort: sortMode, bucket: statusBucket }),
    [runs, searchQuery, sortMode, statusBucket],
  );

  // Counts behind the stat chips — computed over the loaded page of runs.
  const statusCounts = useMemo(() => {
    const counts: Record<RunBucket | 'all', number> = {
      all: runs.length, awaiting_human: 0, running: 0, failed: 0, completed: 0, unknown: 0,
    };
    for (const run of runs) {
      counts[bucketFromRunStatus(run.status)] += 1;
    }
    return counts;
  }, [runs]);

  const [rerunningId, setRerunningId] = useState<string | null>(null);
  const rerun = rerunRunner();

  const handleRerun = async (runId: string) => {
    if (!rerun) return;
    setRerunningId(runId);
    try {
      await rerun(runId);
      toast.success('Rerun started.');
    } catch (err: any) {
      toast.error(err?.message || 'Could not restart this run.');
    } finally {
      setRerunningId(null);
    }
  };

  const openRun = (runId: string) => {
    if (!runId) return;
    navigate(runDetailPath(runId));
  };

  const totalPages = pagination.totalPages || 1;
  const pageNumbers: number[] = [];
  for (let i = 1; i <= Math.min(totalPages, 5); i++) {
    pageNumbers.push(i);
  }

  return (
    <div className="space-y-6" data-testid="runs-page">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-slate-900 dark:text-slate-50">Runs</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
            Monitor and manage your runs — each one streams a generation session.
          </p>
        </div>
        <Button onClick={() => navigate('/generator')}>
          <Play className="h-4 w-4 mr-2" /> New run
        </Button>
      </div>

      {/* Summary stat chips + search / sort — one unified filter row, all client-side */}
      <Card padding="lg">
        <p className="text-xs text-slate-500 dark:text-slate-400 mb-3">
          Filter by <GlossaryTooltip term="Run" /> status, then drill into any <GlossaryTooltip term="Session" /> it produced.
        </p>
        {/* Stat chips: counts double as the status filter. The chips cover every
            status option, so no separate status dropdown exists anymore — the
            only remaining <select> below is the SORT control (a different axis). */}
        <div
          className="flex flex-wrap gap-2 mb-4"
          role="group"
          aria-label="Filter runs by status"
          data-testid="runs-status-chips"
        >
          {STATUS_CHIPS.map((chip) => {
            const isActive = (chip.value === 'all' && statusBucket === null) || chip.value === statusBucket;
            const count = chip.value === 'all' ? statusCounts.all : statusCounts[chip.value];
            return (
              <button
                key={chip.value}
                type="button"
                aria-pressed={isActive}
                data-testid={`runs-status-chip-${chip.value}`}
                onClick={() => setStatusBucket(chip.value === 'all' ? null : (chip.value as RunBucket))}
                className={`inline-flex items-center gap-2 rounded-full px-4 py-2 text-sm font-medium border transition-colors max-md:min-h-[44px] ${
                  isActive
                    ? 'bg-brand-primary text-white border-brand-primary'
                    : 'bg-white dark:bg-slate-800 text-slate-600 dark:text-slate-300 border-slate-300 dark:border-slate-600 hover:border-brand-primary'
                }`}
              >
                {chip.label}
                <span
                  className={`inline-flex items-center justify-center min-w-[1.5rem] px-1.5 py-0.5 rounded-full text-xs font-semibold ${
                    isActive
                      ? 'bg-white/20 text-white'
                      : 'bg-slate-100 dark:bg-slate-700 text-slate-600 dark:text-slate-300'
                  }`}
                  data-testid={`runs-status-chip-count-${chip.value}`}
                >
                  {count}
                </span>
              </button>
            );
          })}
        </div>

        <div className="flex flex-col sm:flex-row gap-3">
          <label className="sr-only" htmlFor="runs-search">Search runs</label>
          <input
            id="runs-search"
            type="text"
            placeholder="Search runs by name, id, status or date…"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            data-testid="runs-search-input"
            className="flex-1 px-3 py-2 text-sm border border-slate-300 dark:border-slate-500 dark:border-slate-600 rounded-lg bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-50 focus:outline-none focus:ring-2 focus:ring-brand-primary"
          />
          <label className="sr-only" htmlFor="runs-sort">Sort runs</label>
          <select
            id="runs-sort"
            value={sortMode}
            onChange={(e) => setSortMode(e.target.value as RunSortMode)}
            data-testid="runs-sort-select"
            className="px-3 py-2 text-sm border border-slate-300 dark:border-slate-500 dark:border-slate-600 rounded-lg bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-50 focus:outline-none focus:ring-2 focus:ring-brand-primary"
          >
            {RUN_SORT_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>{option.label}</option>
            ))}
          </select>
        </div>

      </Card>

      {/* Error state */}
      {error && (
        <Card className="p-4 border-red-200 bg-red-50 dark:bg-red-950/30 dark:border-red-800" data-testid="runs-error-state">
          <p className="text-sm text-red-600 dark:text-red-400">{error}</p>
        </Card>
      )}

      {/* Loading state */}
      {loading ? (
        <Card padding="lg">
          <div className="flex items-center justify-center py-12">
            <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-brand-primary" />
          </div>
        </Card>
      ) : runs.length === 0 ? (
        <Card variant="empty-state" padding="lg" data-testid="runs-empty-state">
          <div className="text-center space-y-3">
            <p className="text-slate-700 dark:text-slate-300 font-semibold">No runs yet</p>
            <p className="text-sm text-slate-500 dark:text-slate-400 max-w-md mx-auto">
              A <GlossaryTooltip term="Run" /> is one end-to-end pipeline execution. Start one and watch its{' '}
              <GlossaryTooltip term="Session" /> stream the <GlossaryTooltip term="Generation" /> here.
            </p>
            <Button onClick={() => navigate('/generator')}>Start a run</Button>
          </div>
        </Card>
      ) : visibleRuns.length === 0 ? (
        <Card variant="empty-state" padding="lg" data-testid="runs-no-match-state">
          <div className="text-center space-y-2">
            <p className="text-slate-700 dark:text-slate-300 font-semibold">No runs match this filter</p>
            <p className="text-sm text-slate-500 dark:text-slate-400">
              Try a different search term or clear the status chips.
            </p>
          </div>
        </Card>
      ) : (
        /* Runs table */
        <Card padding="none" className="overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full text-sm" data-testid="runs-table">
              <thead className="bg-slate-50 dark:bg-slate-700/50 dark:bg-slate-800 border-b border-slate-200 dark:border-slate-600 dark:border-slate-700">
                <tr>
                  <th className="px-6 py-3 text-left font-semibold text-slate-600 dark:text-slate-400">Run</th>
                  <th className="px-6 py-3 text-left font-semibold text-slate-600 dark:text-slate-400">Status</th>
                  <th className="px-6 py-3 text-left font-semibold text-slate-600 dark:text-slate-400">Started</th>
                  <th className="px-6 py-3 text-right font-semibold text-slate-600 dark:text-slate-400">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200 dark:divide-slate-600 dark:divide-slate-700">
                {visibleRuns.map((run) => {
                  const bucket = bucketFromRunStatus(run.status);
                  const label = formatRunLabel(run);
                  return (
                    <motion.tr
                      key={run.id}
                      // P2-1 — shared element id; the run detail view reuses it.
                      layoutId={`run-${run.id}`}
                      transition={RUN_SHARED_SPRING}
                      data-testid={`run-row-${run.id}`}
                      tabIndex={0}
                      role="link"
                      aria-label={`Open run: ${label}`}
                      onClick={() => openRun(run.id)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter' || event.key === ' ') {
                          event.preventDefault();
                          openRun(run.id);
                        }
                      }}
                      className="hover:bg-slate-50 dark:hover:bg-slate-700/50 dark:hover:bg-slate-800/50 transition-colors cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary"
                    >
                      <td className="px-6 py-4">
                        <div className="font-medium text-slate-900 dark:text-slate-50" data-testid={`run-label-${run.id}`}>
                          {label}
                        </div>
                        <div className="text-xs text-slate-500 dark:text-slate-400" title={run.id}>
                          {sanitizeIdDisplay(run.id)}
                        </div>
                        {bucket === 'running' && (
                          <div
                            className="mt-2 flex items-center gap-2 max-w-[240px]"
                            data-testid={`run-progress-${run.id}`}
                            aria-label={`In progress — ${humanizeRunStatus(run.status) || 'running'}`}
                          >
                            <div className="h-1.5 flex-1 rounded-full bg-slate-200 dark:bg-slate-700 overflow-hidden">
                              <div
                                className="h-full rounded-full bg-brand-primary animate-pulse transition-all duration-500 ease-out"
                                style={{ width: `${runningProgressPct(run.status)}%` }}
                              />
                            </div>
                            <span className="text-xs text-slate-500 dark:text-slate-400 whitespace-nowrap">
                              {humanizeRunStatus(run.status) || 'Running'}
                            </span>
                          </div>
                        )}
                      </td>
                      <td className="px-6 py-4">
                        <span
                          className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium ${runBucketChipClass(bucket)}`}
                          data-testid={`run-status-${run.id}`}
                        >
                          {run.status || 'unknown'}
                        </span>
                      </td>
                      <td className="px-6 py-4 text-slate-500 dark:text-slate-400">
                        {(() => {
                          const relative = formatRelativeTimestamp(run.created_at);
                          if (!relative) return '—';
                          return (
                            <span
                              title={formatAbsoluteTimestamp(run.created_at) || run.created_at}
                              data-testid={`run-started-${run.id}`}
                            >
                              {relative}
                            </span>
                          );
                        })()}
                      </td>
                      <td className="px-6 py-4 text-right">
                        <div className="flex items-center justify-end gap-3">
                          {rerun ? (
                            <button
                              type="button"
                              title={`Restart ${label}`}
                              aria-label={`Retry ${label}`}
                              data-testid={`run-retry-button-${run.id}`}
                              disabled={rerunningId === run.id}
                              onClick={(event) => { event.stopPropagation(); void handleRerun(run.id); }}
                              className="px-3 py-1.5 text-xs font-semibold rounded-md border border-slate-300 dark:border-slate-600 text-slate-700 dark:text-slate-200 hover:border-brand-primary disabled:opacity-50 max-md:min-h-[44px] max-md:min-w-[44px]"
                            >
                              {rerunningId === run.id ? 'Starting…' : 'Retry'}
                            </button>
                          ) : (
                            <button
                              type="button"
                              disabled
                              title="Requires backend rerun endpoint"
                              aria-label={`Retry ${label} — requires backend rerun endpoint`}
                              data-testid={`run-retry-button-${run.id}`}
                              onClick={(event) => event.stopPropagation()}
                              className="px-3 py-1.5 text-xs font-semibold rounded-md border border-slate-200 dark:border-slate-600 text-slate-500 dark:text-slate-400 opacity-50 cursor-not-allowed max-md:min-h-[44px] max-md:min-w-[44px]"
                            >
                              Retry
                            </button>
                          )}
                          <button
                            type="button"
                            data-testid={`run-open-button-${run.id}`}
                            onClick={(event) => { event.stopPropagation(); openRun(run.id); }}
                            className="text-brand-primary hover:text-brand-primary/80 dark:text-brand-primary text-sm font-medium max-md:min-h-[44px] max-md:min-w-[44px] max-md:flex max-md:items-center"
                          >
                            View
                          </button>
                        </div>
                      </td>
                    </motion.tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {!rerun && (
            <p
              className="px-6 py-3 text-xs text-slate-500 dark:text-slate-400 border-t border-slate-200 dark:border-slate-600 dark:border-slate-700"
              data-testid="runs-retry-limitation-note"
            >
              Replaying a finished run needs a backend rerun endpoint — until it exists, Retry stays disabled rather than
              pretending to work.
            </p>
          )}

          {/* Pagination */}
          {totalPages > 1 && (
            <div className="flex items-center justify-between px-6 py-3 border-t border-slate-200 dark:border-slate-600 dark:border-slate-700">
              <span className="text-sm text-slate-500 dark:text-slate-400">
                Page {pagination.page} of {totalPages} ({pagination.totalItems} total)
              </span>
              <div className="flex items-center gap-1">
                <button
                  onClick={() => setPagination((p) => ({ ...p, page: Math.max(1, p.page - 1) }))}
                  disabled={pagination.page <= 1}
                  className="p-1 rounded hover:bg-slate-100 dark:hover:bg-slate-700 disabled:opacity-40"
                >
                  <ChevronLeft className="h-4 w-4 text-slate-600 dark:text-slate-400" />
                </button>
                {pageNumbers.map((pageNum) => (
                  <button
                    key={pageNum}
                    onClick={() => setPagination((p) => ({ ...p, page: pageNum }))}
                    className={`w-8 h-8 rounded text-sm font-medium ${
                      pagination.page === pageNum
                        ? 'bg-brand-primary text-white'
                        : 'text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700'
                    }`}
                  >
                    {pageNum}
                  </button>
                ))}
                <button
                  onClick={() => setPagination((p) => ({ ...p, page: Math.min(totalPages, p.page + 1) }))}
                  disabled={pagination.page >= totalPages}
                  className="p-1 rounded hover:bg-slate-100 dark:hover:bg-slate-700 disabled:opacity-40"
                >
                  <ChevronRight className="h-4 w-4 text-slate-600 dark:text-slate-400" />
                </button>
              </div>
            </div>
          )}
        </Card>
      )}
    </div>
  );
};

export default PipelineDashboardPage;
