// SPDX-License-Identifier: MPL-2.0
/**
 * Proposals Inbox — the human end of the guarded remediation loop.
 *
 * The drift lane can COMMISSION a proposal ("Propose AI fix") and the backend
 * (routers/remediation.py + routers/approvals.py) can decide, apply and roll it
 * back — this page is the surface that closes the loop: list every proposal,
 * open one, review its gates/diff/blast radius, approve/reject it, or roll an
 * applied fix back. It mirrors DriftInboxPage's structure on purpose:
 *
 *   - three DISTINCT load states (loading skeleton / error panel with retry /
 *     genuinely-empty message) — a broken query must never read as "no proposals";
 *   - server-side status filter chips (the backend implements `?status=`);
 *   - master–detail split at xl+ (list left, RemediationProposalCard right),
 *     slide-over below xl — the SAME card the drift inbox's CTA feeds into;
 *   - keyboard nav: j/k move the cursor, Enter opens, Escape closes;
 *   - deep link `/proposals-inbox?proposal=<id>` auto-opens that proposal.
 *
 * HONESTY RULES (inherited from services/remediationService):
 *   - every action toasts the SERVER'S answer — a failed approve/reject/rollback
 *     shows the server's own words, never a fabricated success;
 *   - decisions are asynchronous downstream (Celery apply), so after an action
 *     that does not already report a terminal status the page POLLS the proposal
 *     every 2s for up to 30s, then says so and leaves the manual Refresh button
 *     as the fallback instead of spinning forever.
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import toast from 'react-hot-toast';
import { ClipboardCheck, RefreshCw, X } from 'lucide-react';

import Card from '../ui/Card';
import Button from '../ui/Button';
import { Skeleton } from '../ui/Skeleton';
import RemediationProposalCard from '../pipeline/RemediationProposalCard';
import { useAppStore } from '../store/useAppStore';
import { normalizeRole } from '../constants/roles';
import type { Role } from '../constants/roles';
import {
  approveProposal,
  getProposal,
  listProposals,
  rejectProposal,
  rollbackProposal,
} from '../services/remediationService';
import type { ProposalStatus, RemediationProposal } from '../services/remediationService';

/** Lifecycle polling cadence after a decision (backend transitions via Celery). */
export const PROPOSAL_POLL_INTERVAL_MS = 2000;
/** After this long without a terminal status, stop and offer manual refresh. */
export const PROPOSAL_POLL_TIMEOUT_MS = 30_000;

/** Full backend vocabulary (mirrors ProposalStatus in services/remediationService). */
const ALL_STATUSES: ProposalStatus[] = [
  'drafted',
  'gated',
  'approved',
  'applied',
  'rejected',
  'rolled_back',
  'expired',
];

/** The four statuses worth a permanent chip; the rest collapse behind "More". */
const PRIMARY_STATUSES: ProposalStatus[] = ['drafted', 'approved', 'rejected', 'applied'];

/** Statuses that mean "the lifecycle stopped moving on its own" (per plan). */
const TERMINAL_STATUSES = ['approved', 'rejected', 'failed', 'applied'] as const;

type LoadState = 'loading' | 'ready' | 'error';
type BusyAction = 'approve' | 'reject' | 'rollback' | null;

const isTerminal = (status: string): boolean =>
  (TERMINAL_STATUSES as readonly string[]).includes(status);

const localizeMoment = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  return moment.toLocaleString();
};

/** Status pill palette — same visual grammar as the drift rows. */
const STATUS_PILL_CLASSES: Record<ProposalStatus, string> = {
  drafted: 'bg-slate-100 text-slate-700 border-slate-200 dark:bg-slate-700 dark:text-slate-200 dark:border-slate-600',
  gated: 'bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-900',
  approved:
    'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-900',
  applied:
    'bg-violet-50 text-violet-700 border-violet-200 dark:bg-violet-950/40 dark:text-violet-300 dark:border-violet-900',
  rejected: 'bg-red-50 text-red-700 border-red-200 dark:bg-red-950/40 dark:text-red-300 dark:border-red-900',
  rolled_back:
    'bg-orange-50 text-orange-700 border-orange-200 dark:bg-orange-950/40 dark:text-orange-300 dark:border-orange-900',
  expired: 'bg-gray-100 text-gray-700 border-gray-200 dark:bg-gray-800 dark:text-gray-300 dark:border-gray-700',
};

/**
 * The Tailwind `xl:` breakpoint expressed in JS — the detail pane changes shape
 * at xl (slide-over below, inline column above), so CSS alone would mount BOTH.
 * Guarded for bare jsdom; absent matchMedia ⇒ behave like "below xl".
 */
const XL_MIN_WIDTH_PX = 1280;
const useIsWideScreen = (): boolean => {
  const [isWide, setIsWide] = useState(false);
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mediaQuery = window.matchMedia(`(min-width: ${XL_MIN_WIDTH_PX}px)`);
    setIsWide(mediaQuery.matches);
    const onChange = (mediaEvent: MediaQueryListEvent) => setIsWide(mediaEvent.matches);
    if (typeof mediaQuery.addEventListener === 'function') {
      mediaQuery.addEventListener('change', onChange);
      return () => mediaQuery.removeEventListener('change', onChange);
    }
    mediaQuery.addListener(onChange);
    return () => mediaQuery.removeListener(onChange);
  }, []);
  return isWide;
};

const ProposalsInboxPage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();

  // --- filters (server-side: ?status= is implemented by the backend) ---------
  const [statusFilter, setStatusFilter] = useState<ProposalStatus | ''>('');
  const [moreStatusesOpen, setMoreStatusesOpen] = useState(false);

  const [proposals, setProposals] = useState<RemediationProposal[]>([]);
  const [loadState, setLoadState] = useState<LoadState>('loading');
  const [loadError, setLoadError] = useState('');
  const [reloadNonce, setReloadNonce] = useState(0);

  const [selectedId, setSelectedId] = useState<string | null>(null);

  // Detail state — the card is PRESENTATIONAL: this page owns every fetch.
  const [detailProposal, setDetailProposal] = useState<RemediationProposal | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailNonce, setDetailNonce] = useState(0);

  const [busyAction, setBusyAction] = useState<BusyAction>(null);

  /** Master-detail shape switch (slide-over below xl, inline column at xl+). */
  const isWideScreen = useIsWideScreen();
  /** Row highlighted by j/k — the cursor, not necessarily the open detail. */
  const [cursorId, setCursorId] = useState<string | null>(null);

  /**
   * CURRENT USER ROLE — read from the app store exactly where the rest of the
   * shell reads identity (`state.user.roles.global`, falling back to a bare
   * `role` field the way useAppStore's own admin checks do). No user ⇒ null,
   * and the card then disables its decision buttons with the reason shown —
   * guessing a role here would be a privilege lie.
   */
  const currentUserRole: Role | null = useAppStore((state) => {
    const raw = state.user?.roles?.global ?? (state.user as unknown as { role?: unknown })?.role;
    return typeof raw === 'string' && raw.length > 0 ? normalizeRole(raw) : null;
  });

  // --- list loading ----------------------------------------------------------
  const loadProposals = useCallback(async () => {
    setLoadState('loading');
    setLoadError('');
    try {
      const rows = await listProposals(statusFilter || undefined);
      setProposals(rows);
      setLoadState('ready');
    } catch (err) {
      const message = err instanceof Error ? err.message : 'unknown error';
      setLoadError(message);
      setProposals([]);
      setLoadState('error');
    }
  }, [statusFilter]);

  useEffect(() => {
    void loadProposals();
  }, [loadProposals, reloadNonce]);

  // Deep link (?proposal=<id>) — same arrival pattern as the drift inbox's bell.
  // The requested proposal may sit outside the current filter, so it is fetched
  // by id when it is not among the loaded rows.
  useEffect(() => {
    const requested = searchParams.get('proposal');
    if (!requested) return;
    setSelectedId(requested);
    if (proposals.some((row) => row.id === requested)) return;
    let cancelled = false;
    getProposal(requested)
      .then((proposal) => {
        if (!cancelled) {
          setProposals((previous) => [proposal, ...previous.filter((row) => row.id !== proposal.id)]);
        }
      })
      .catch((err) => {
        console.debug('[proposals-inbox] deep-linked proposal could not be loaded:', err);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams]);

  // Detail fetch — keyed by selection; re-runs on manual refresh of the pane.
  useEffect(() => {
    if (!selectedId) {
      setDetailProposal(null);
      setDetailError(null);
      setDetailLoading(false);
      return;
    }
    let cancelled = false;
    setDetailLoading(true);
    setDetailError(null);
    getProposal(selectedId)
      .then((proposal) => {
        if (cancelled) return;
        setDetailProposal(proposal);
        setDetailLoading(false);
      })
      .catch((err) => {
        if (cancelled) return;
        setDetailError(err instanceof Error ? err.message : 'unknown error');
        setDetailProposal(null);
        setDetailLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedId, detailNonce]);

  // --- lifecycle polling (2s cadence, 30s deadline, manual refresh fallback) --
  const pollTimerRef = useRef<number | null>(null);

  const stopLifecyclePolling = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  // A new selection or an unmount must never leave a poll writing into a stale pane.
  useEffect(() => stopLifecyclePolling, [stopLifecyclePolling]);
  useEffect(() => {
    stopLifecyclePolling();
  }, [selectedId, stopLifecyclePolling]);

  /** Patch the list row AND the open detail from one authoritative proposal. */
  const patchProposal = useCallback((updated: RemediationProposal) => {
    setProposals((previous) => previous.map((row) => (row.id === updated.id ? updated : row)));
    setDetailProposal((previous) => (previous && previous.id === updated.id ? updated : previous));
  }, []);

  const startLifecyclePolling = useCallback(
    (proposalId: string) => {
      stopLifecyclePolling();
      const startedAt = Date.now();
      const tick = async () => {
        try {
          const fresh = await getProposal(proposalId);
          patchProposal(fresh);
          if (isTerminal(fresh.status)) {
            stopLifecyclePolling();
            void loadProposals();
            return;
          }
        } catch {
          // A transient poll failure must not kill the watch — the deadline below
          // still bounds the wait, and the Refresh button remains available.
        }
        if (Date.now() - startedAt >= PROPOSAL_POLL_TIMEOUT_MS) {
          stopLifecyclePolling();
          toast('Still waiting on the lifecycle update — press Refresh to check again.');
          return;
        }
        pollTimerRef.current = window.setTimeout(() => {
          void tick();
        }, PROPOSAL_POLL_INTERVAL_MS);
      };
      pollTimerRef.current = window.setTimeout(() => {
        void tick();
      }, PROPOSAL_POLL_INTERVAL_MS);
    },
    [loadProposals, patchProposal, stopLifecyclePolling],
  );

  // --- keyboard navigation (j/k cursor, Enter opens, Escape closes) ----------
  const closeDetail = useCallback(() => {
    setSelectedId(null);
    if (searchParams.get('proposal')) {
      const next = new URLSearchParams(searchParams);
      next.delete('proposal');
      setSearchParams(next, { replace: true });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams]);

  const selectProposal = (proposalId: string) => {
    setSelectedId(proposalId);
    setCursorId(proposalId);
  };

  useEffect(() => {
    const onKeyDown = (keyboardEvent: KeyboardEvent) => {
      const target = keyboardEvent.target as HTMLElement | null;
      if (target) {
        const tag = target.tagName;
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable) return;
      }
      if (keyboardEvent.metaKey || keyboardEvent.ctrlKey || keyboardEvent.altKey) return;
      if (keyboardEvent.key === 'j' || keyboardEvent.key === 'k') {
        if (proposals.length === 0) return;
        keyboardEvent.preventDefault();
        setCursorId((previous) => {
          const currentIndex = previous ? proposals.findIndex((row) => row.id === previous) : -1;
          const delta = keyboardEvent.key === 'j' ? 1 : -1;
          const nextIndex = Math.min(proposals.length - 1, Math.max(0, currentIndex + delta));
          return proposals[nextIndex]?.id ?? previous;
        });
      } else if (keyboardEvent.key === 'Enter') {
        if (cursorId) selectProposal(cursorId);
      } else if (keyboardEvent.key === 'Escape') {
        closeDetail();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [proposals, cursorId, searchParams]);

  // Scroll the cursor row into view (guarded: bare jsdom lacks scrollIntoView).
  useEffect(() => {
    if (!cursorId) return;
    const node = document.querySelector(`[data-testid="proposal-row-${cursorId}"]`);
    if (node && typeof (node as HTMLElement).scrollIntoView === 'function') {
      (node as HTMLElement).scrollIntoView({ block: 'nearest' });
    }
  }, [cursorId]);

  // Keep the j/k cursor meaningful: fall back to the selection, then the first row.
  useEffect(() => {
    if (cursorId && proposals.some((row) => row.id === cursorId)) return;
    setCursorId(selectedId ?? proposals[0]?.id ?? null);
  }, [proposals, selectedId, cursorId]);

  // --- actions: honest toasts, no fake success --------------------------------
  const handleApprove = async (comment?: string) => {
    if (!selectedId) return;
    setBusyAction('approve');
    try {
      const envelope = await approveProposal(selectedId, comment);
      patchProposal(envelope.item);
      toast.success(`Approved — proposal ${selectedId.slice(0, 8)} is now '${envelope.item.status}'.`);
      if (isTerminal(envelope.item.status)) {
        void loadProposals();
      } else {
        // Apply runs through Celery: watch the lifecycle until it lands or times out.
        startLifecyclePolling(selectedId);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not approve the proposal.');
    } finally {
      setBusyAction(null);
    }
  };

  const handleReject = async (reason?: string) => {
    if (!selectedId) return;
    setBusyAction('reject');
    try {
      const envelope = await rejectProposal(selectedId, reason);
      patchProposal(envelope.item);
      toast.success(`Rejected — proposal ${selectedId.slice(0, 8)} is now '${envelope.item.status}'.`);
      void loadProposals();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not reject the proposal.');
    } finally {
      setBusyAction(null);
    }
  };

  const handleRollback = async () => {
    if (!selectedId) return;
    setBusyAction('rollback');
    try {
      const envelope = await rollbackProposal(selectedId);
      patchProposal(envelope.item);
      toast.success(`Rolled back — proposal ${selectedId.slice(0, 8)} is now '${envelope.item.status}'.`);
      void loadProposals();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not roll back the proposal.');
    } finally {
      setBusyAction(null);
    }
  };

  const handleRefresh = () => {
    setReloadNonce((nonce) => nonce + 1);
    setDetailNonce((nonce) => nonce + 1);
  };

  const toggleStatus = (status: ProposalStatus) =>
    setStatusFilter((previous) => (previous === status ? '' : status));

  const secondaryStatuses = ALL_STATUSES.filter((status) => !PRIMARY_STATUSES.includes(status));
  // Never hide the ACTIVE filter: a selected chip inside the overflow stays visible.
  const showSecondary = moreStatusesOpen || Boolean(statusFilter && !PRIMARY_STATUSES.includes(statusFilter));

  const statusChip = (status: ProposalStatus) => (
    <button
      key={status}
      type="button"
      aria-pressed={statusFilter === status}
      data-testid={`proposal-status-${status}`}
      onClick={() => toggleStatus(status)}
      className={`px-3 py-1 rounded-full text-xs font-semibold capitalize border transition max-md:min-h-[44px] max-md:px-3 max-md:py-2 ${
        statusFilter === status
          ? 'bg-brand-primary text-white border-brand-primary'
          : 'bg-white text-slate-600 border-slate-300 hover:bg-slate-50 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-600'
      }`}
    >
      {status.replace('_', ' ')}
    </button>
  );

  return (
    <div className="space-y-6" data-testid="proposals-inbox-page">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold text-slate-900 dark:text-slate-50">Proposals</h1>
          <p className="mt-1 text-slate-600 dark:text-slate-300">
            Remediation drafts awaiting review — gates, diffs and the decision record.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="secondary"
            size="sm"
            data-testid="proposals-refresh"
            onClick={handleRefresh}
          >
            <RefreshCw className="mr-2 h-4 w-4" />
            Refresh
          </Button>
        </div>
      </div>

      {/* MASTER–DETAIL SPLIT at xl+: list LEFT, detail RIGHT (drift-inbox grammar). */}
      <div className="grid gap-6 xl:grid-cols-[auto_1fr] items-start">
        <Card padding="none" className="xl:w-96" data-testid="proposals-list-card">
          {/* Status filter chips — ALL statuses the backend vocabulary supports;
              the secondary three collapse behind "More" unless one is active. */}
          <div className="p-4 border-b border-slate-200 dark:border-slate-600 space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                Status
              </span>
              <button
                type="button"
                aria-pressed={statusFilter === ''}
                data-testid="proposal-status-all"
                onClick={() => setStatusFilter('')}
                className={`px-3 py-1 rounded-full text-xs font-semibold border transition max-md:min-h-[44px] max-md:px-3 max-md:py-2 ${
                  statusFilter === ''
                    ? 'bg-brand-primary text-white border-brand-primary'
                    : 'bg-white text-slate-600 border-slate-300 hover:bg-slate-50 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-600'
                }`}
              >
                All
              </button>
              {PRIMARY_STATUSES.map(statusChip)}
              {!showSecondary && (
                <button
                  type="button"
                  data-testid="proposal-status-more"
                  aria-expanded={false}
                  onClick={() => setMoreStatusesOpen(true)}
                  className="px-3 py-1 rounded-full text-xs font-semibold border border-dashed border-slate-300 text-slate-500 hover:bg-slate-50 dark:border-slate-600 dark:text-slate-400 dark:hover:bg-slate-800 transition max-md:min-h-[44px] max-md:px-3 max-md:py-2"
                >
                  More
                </button>
              )}
              {showSecondary && secondaryStatuses.map(statusChip)}
            </div>
            {statusFilter !== '' && (
              <Button
                variant="ghost"
                size="sm"
                data-testid="proposals-clear-filters"
                onClick={() => setStatusFilter('')}
              >
                <X className="mr-1 h-3.5 w-3.5" />
                Clear filter
              </Button>
            )}
          </div>

          {/* LOADING / ERROR / EMPTY / ROWS are four different pictures */}
          <div className="divide-y divide-slate-200 dark:divide-slate-600">
            {loadState === 'loading' ? (
              <div
                className="p-6 space-y-4"
                data-testid="proposals-loading-state"
                role="status"
                aria-live="polite"
              >
                <span className="sr-only">Loading remediation proposals</span>
                {[0, 1, 2].map((row) => (
                  <div key={row} className="flex items-center gap-3">
                    <Skeleton className="h-6 w-24 rounded-full" />
                    <Skeleton className="h-4 flex-1" />
                    <Skeleton className="h-4 w-28" />
                  </div>
                ))}
              </div>
            ) : loadState === 'error' ? (
              <div className="p-8 text-center space-y-3" data-testid="proposals-error-state" role="alert">
                <p className="text-sm font-semibold text-red-600 dark:text-red-400">
                  Couldn&apos;t load the proposals inbox ({loadError}).
                </p>
                <p className="text-sm text-slate-500 dark:text-slate-400">
                  Whether anything is pending a decision is UNKNOWN right now — that is not the
                  same as &ldquo;nothing pending&rdquo;.
                </p>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="proposals-retry-button"
                  onClick={() => setReloadNonce((nonce) => nonce + 1)}
                >
                  Retry
                </Button>
              </div>
            ) : proposals.length === 0 ? (
              <div className="p-12 text-center space-y-3" data-testid="proposals-empty-state">
                <ClipboardCheck className="mx-auto h-8 w-8 text-slate-400" />
                <p className="text-base font-semibold text-slate-700 dark:text-slate-300">
                  No remediation proposals match these filters
                </p>
                <p className="text-sm text-slate-500 dark:text-slate-400">
                  Commission one from the drift inbox (&ldquo;Propose AI fix&rdquo;), or widen the
                  status filter.
                </p>
              </div>
            ) : (
              proposals.map((proposal) => (
                <button
                  key={proposal.id}
                  type="button"
                  data-testid={`proposal-row-${proposal.id}`}
                  aria-current={cursorId === proposal.id ? 'true' : undefined}
                  onClick={() => selectProposal(proposal.id)}
                  className={`w-full text-left p-4 flex flex-wrap items-center gap-3 hover:bg-slate-50 dark:hover:bg-slate-700/50 transition-colors ${
                    cursorId === proposal.id ? 'bg-slate-50 dark:bg-slate-700/40 ring-2 ring-inset ring-brand-primary/60' : ''
                  }`}
                >
                  <span
                    className={`shrink-0 px-2 py-0.5 rounded-full text-xs font-semibold capitalize border ${
                      STATUS_PILL_CLASSES[proposal.status] ?? STATUS_PILL_CLASSES.drafted
                    }`}
                    data-testid={`proposal-row-status-${proposal.id}`}
                  >
                    {proposal.status.replace('_', ' ')}
                  </span>
                  <span
                    className="text-sm font-semibold text-slate-900 dark:text-slate-50 flex-1 truncate"
                    data-testid={`proposal-row-title-${proposal.id}`}
                  >
                    {proposal.title || '—'}
                  </span>
                  <span className="text-xs text-slate-500 dark:text-slate-400">
                    {localizeMoment(proposal.created_at)}
                  </span>
                  {proposal.drift_event_id && (
                    <span
                      className="font-mono text-xs text-slate-400 dark:text-slate-500 truncate"
                      data-testid={`proposal-row-drift-${proposal.id}`}
                    >
                      drift {proposal.drift_event_id}
                    </span>
                  )}
                </button>
              ))
            )}
          </div>
        </Card>

        {/* DETAIL PANE — the orphaned card, finally mounted. ONE body of content,
            TWO shapes: inline column at xl+ (drift-inbox grammar), slide-over below.
            Exactly one shape mounts at a time — never both. */}
        <div className="min-w-0 flex-1">
          {selectedId && isWideScreen ? (
            <div
              className="rounded-xl border border-slate-200 dark:border-slate-700 shadow-sm"
              data-testid="proposals-detail-inline"
            >
              <RemediationProposalCard
                proposal={detailLoading ? null : detailProposal}
                error={detailError}
                currentUserRole={currentUserRole}
                isEmergencyApprover={false}
                busy={busyAction}
                onApprove={() => void handleApprove()}
                onReject={(reason) => void handleReject(reason)}
                onRollback={() => void handleRollback()}
              />
            </div>
          ) : (
            <p
              className="p-6 text-sm text-slate-400 dark:text-slate-500"
              data-testid="proposals-detail-placeholder"
            >
              Select a proposal (or press j / k, then Enter) to inspect its gates, diff and
              decision controls.
            </p>
          )}
        </div>
      </div>

      {/* Below xl the detail remains a slide-over — one screen, one job. */}
      {selectedId && !isWideScreen && (
        <div
          className="fixed inset-0 bg-black/60 z-40 transition-opacity"
          data-testid="proposals-detail-overlay"
          onClick={closeDetail}
        >
          <div
            className="fixed inset-y-0 right-0 w-full max-w-3xl bg-white dark:bg-slate-900 z-50 shadow-2xl overflow-y-auto p-4"
            data-testid="proposals-detail-panel"
            onClick={(mouseEvent) => mouseEvent.stopPropagation()}
          >
            <div className="flex justify-end mb-2">
              <button
                type="button"
                onClick={closeDetail}
                data-testid="proposals-detail-close"
                aria-label="Close proposal detail"
                className="p-2 rounded-full text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 focus:outline-none focus:ring-2 focus:ring-brand-primary"
              >
                <X className="h-5 w-5" />
              </button>
            </div>
            <RemediationProposalCard
              proposal={detailLoading ? null : detailProposal}
              error={detailError}
              currentUserRole={currentUserRole}
              isEmergencyApprover={false}
              busy={busyAction}
              onApprove={() => void handleApprove()}
              onReject={(reason) => void handleReject(reason)}
              onRollback={() => void handleRollback()}
            />
          </div>
        </div>
      )}

      {/* Keyboard hints — a cheap affordance for a keyboard-first workflow. */}
      <p className="text-xs text-slate-400 dark:text-slate-500" data-testid="proposals-keyboard-hint">
        j/k navigate, Enter select, Esc close
      </p>
    </div>
  );
};

export default ProposalsInboxPage;
