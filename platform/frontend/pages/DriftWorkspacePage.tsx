// SPDX-License-Identifier: MPL-2.0
/**
 * Drift Workspace — ONE surface for the whole drift journey.
 *
 * The drift lane used to live in TWO inboxes with a broken handoff: Drift Inbox
 * for events, Proposals Inbox for drafts, and a navigation jump between them
 * that lost context. This page joins the two streams into staged rows:
 *
 *   - STAGES (needs-me / fixing / fixed / dismissed) own the lifecycle slice;
 *     `?stage=` is the single source of truth, so a stage is linkable.
 *   - Every row is an event carrying an attached-proposal chip ("AI fix
 *     proposed — gates x/y — awaiting your approval"), or an orphan proposal
 *     when no event carries it (legal: CreateProposalRequest.drift_event_id
 *     is optional). Row clicks open detail IN PLACE — no navigation.
 *   - The join is CLIENT-SIDE over one unfiltered `listProposals` fetch
 *     (≤100 ceiling accepted for v1); events stay SERVER-filtered/paged so
 *     paging through a year of drift does not download a year of drift.
 *
 * HONESTY RULES (inherited from DriftInboxPage / ProposalsInboxPage):
 *   - loading / errored / genuinely-empty are three DIFFERENT pictures — a
 *     broken query rendered as "nothing drifted" would teach operators to
 *     distrust a detector that is working perfectly;
 *   - every action toasts the SERVER'S answer — never a fabricated success;
 *   - badges render `effective_status` (a snooze expires by server arithmetic);
 *   - decisions are asynchronous downstream (Celery apply), so after an action
 *     that does not report a terminal status the page POLLS the proposal
 *     every 2s for up to 30s, then says so and leaves manual Refresh.
 *
 * Scope notes: the Propose CTA morphs in place into the proposal card (T7);
 * the Decide section (T9) offers the three reconciliation directions, with
 * Acknowledge/Snooze demoted into a "More triage" menu. Safety-confirm (T10)
 * and LifecycleStepper remain out of scope; the posture strip (T11) reads
 * GET /events/summary — server counts, clickable segments, independent failure
 * degradation. Deep links: `/drift?event=<id>`
 * and `/drift?proposal=<id>` auto-open the respective detail.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import toast from 'react-hot-toast';
import { BellRing, CalendarClock, ChevronDown, ClipboardCheck, Radar, RefreshCw, X } from 'lucide-react';

import Card from '../ui/Card';
import Button from '../ui/Button';
import Select from '../ui/Select';
import Badge from '../ui/Badge';
import { Skeleton } from '../ui/Skeleton';
import ConfirmDialog from '../ui/ConfirmDialog';
// Lazy-loaded: monaco diff editor is heavy; only needed when a drift row is opened.
const MonacoDiffPreview = React.lazy(() => import('../pipeline/MonacoDiffPreview'));
import RemediationProposalCard from '../pipeline/RemediationProposalCard';
import DriftAlertChannelsPanel from '../components/DriftAlertChannelsPanel';
import MonitoringSchedulesPanel from '../components/MonitoringSchedulesPanel';
import ShadowInfraSection from '../components/ShadowInfraSection';
import DriftTrendsSection from '../components/DriftTrendsSection';
import { useProjectStore } from '../store/useProjectStore';
import { useAppStore } from '../store/useAppStore';
import { normalizeRole } from '../constants/roles';
import type { Role } from '../constants/roles';
import { driftService, proposeRemediationForDrift } from '../services/driftService';
import type { DriftAttributeDiff, DriftEvent, DriftEventFilters, DriftSummary, DriftWorkspaceOption, TriggerScanRequest } from '../services/driftService';
import {
  approveProposal,
  getProposal,
  getProposalTimeline,
  listProposals,
  rejectProposal,
  retryApply,
  rollbackProposal,
} from '../services/remediationService';
import type { ProposalStatus, ProposalTimelineItem, RemediationProposal } from '../services/remediationService';
import LifecycleTimeline, {
  auditItemsToEntries,
  mergeEventTimeline,
} from '../components/LifecycleTimeline';

/** Severity ranks, hottest first — mirrors services/drift/events.SEVERITY_LEVELS. */
const SEVERITIES = ['critical', 'high', 'medium', 'low'] as const;

const SOURCES = [
  { value: '', label: 'Any source' },
  { value: 'tofu', label: 'OpenTofu' },
  { value: 'chef', label: 'Chef' },
  { value: 'puppet', label: 'Puppet' },
  { value: 'ansible', label: 'Ansible' },
  { value: 'cm', label: 'Other CM' },
] as const;

const PAGE_SIZES = [25, 50] as const;

/** Snooze presets (hours) + the bounds the server enforces (0.25 – 720). */
const SNOOZE_PRESETS = [4, 24, 72] as const;
const MIN_SNOOZE_HOURS = 0.25;
const MAX_SNOOZE_HOURS = 720;

/** Debounce for the address search: typing must not fire a query per keystroke. */
const SEARCH_DEBOUNCE_MS = 300;

type LoadState = 'loading' | 'ready' | 'error';

/** Lifecycle polling cadence after a decision (backend transitions via Celery). */
export const PROPOSAL_POLL_INTERVAL_MS = 2000;
/** After this long without a terminal status, stop and offer manual refresh. */
export const PROPOSAL_POLL_TIMEOUT_MS = 30_000;

/** Statuses that end the lifecycle watch. T10: 'approved' is NOT terminal —
 *  the apply runs through Celery AFTER approval, so the watch continues while
 *  'approved' until applied/rejected/rolled_back lands, or the 30s deadline
 *  leaves the honest 'stuck — Retry' offer. ('failed' stays as defensive
 *  vocabulary: isTerminal is string-based even though ProposalStatus omits it;
 *  'expired' stays non-terminal per the card's terminal list.) */
const TERMINAL_STATUSES = ['rejected', 'failed', 'applied', 'rolled_back'] as const;

const isTerminal = (status: string): boolean =>
  (TERMINAL_STATUSES as readonly string[]).includes(status);

const severityBadgeVariant = (severity: string): 'danger' | 'warning' | 'info' | 'neutral' => {
  switch (severity) {
    case 'critical':
      return 'danger';
    case 'high':
      return 'warning';
    case 'medium':
      return 'info';
    default:
      return 'neutral';
  }
};

const localizeMoment = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  return moment.toLocaleString();
};

/** Colored dot / heat-strip segment per severity — mirrors the badge vocabulary. */
const severityColorClass = (severity: string): string => {
  switch (severity) {
    case 'critical':
      return 'bg-red-500';
    case 'high':
      return 'bg-orange-500';
    case 'medium':
      return 'bg-yellow-500';
    default:
      return 'bg-slate-400';
  }
};

/** Relative age ('3h ago') — scannable next to the absolute timestamp. */
const formatAge = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  const minutes = Math.max(0, Math.floor((Date.now() - moment.getTime()) / 60000));
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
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
 * The Tailwind `xl:` breakpoint expressed in JS, because the DETAIL PANE ITSELF
 * changes shape at xl (slide-over below, inline column above) — CSS classes
 * alone would mount BOTH shapes. matchMedia is GUARDED: bare jsdom has no
 * matchMedia, and inventing a wide screen there would render a phantom second
 * detail pane. Absent matchMedia ⇒ behave like 'below xl'.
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

/** Stage vocabulary (§2.2 of the master plan). Default = needs-me. */
const STAGES = ['needs-me', 'fixing', 'fixed', 'dismissed'] as const;
type StageId = (typeof STAGES)[number];

const STAGE_LABELS: Record<StageId, string> = {
  'needs-me': 'Needs me',
  fixing: 'Fixing',
  fixed: 'Fixed',
  dismissed: 'Dismissed',
};

/**
 * Stage → membership. `eventStatuses: null` ⇒ the stage has NO event set
 * (rows are proposals only; event detail is fetched on demand).
 * Proposals are ALWAYS fetched unfiltered (one call, ≤100 rows) and bucketed
 * client-side — the backend `?project=` param scopes them (§2.2).
 */
const STAGE_MEMBERSHIP: Record<
  StageId,
  {
    eventStatuses: string[] | null;
    proposalStatuses: ProposalStatus[];
  }
> = {
  'needs-me': { eventStatuses: ['open'], proposalStatuses: ['drafted', 'gated'] },
  fixing: { eventStatuses: null, proposalStatuses: ['approved'] },
  fixed: { eventStatuses: null, proposalStatuses: ['applied'] },
  dismissed: {
    eventStatuses: ['resolved', 'acknowledged', 'snoozed', 'accepted'],
    proposalStatuses: ['rejected', 'rolled_back', 'expired'],
  },
};

const SEVERITY_RANK: Record<string, number> = { critical: 0, high: 1, medium: 2, low: 3 };
const severityRank = (severity: string): number =>
  Object.prototype.hasOwnProperty.call(SEVERITY_RANK, severity) ? SEVERITY_RANK[severity] : 4;

/** Unified row: an event (optionally carrying its attached proposal) or an orphan proposal. */
type WorkspaceRow =
  | { kind: 'event'; key: string; event: DriftEvent; proposal: RemediationProposal | null }
  | { kind: 'proposal'; key: string; proposal: RemediationProposal };

/**
 * Join events × proposals for one stage.
 * - Every loaded event becomes a row; an attached proposal (join key
 *   `proposal.drift_event_id === event.id`, restricted to the stage's proposal
 *   bucket) renders as a chip ON the event row.
 * - Proposals whose `drift_event_id` is null OR whose event is not among the
 *   loaded rows render as STANDALONE rows (legal: CreateProposalRequest.drift_event_id
 *   is optional; a drafted fix for a settled event still needs a decision).
 * - needs-me sorts severity×age (critical first; oldest detection first within a
 *   severity); orphan proposals carry no severity so they trail the events,
 *   ordered by created_at. Other stages keep server order (events newest-first,
 *   proposals newest-created-first).
 */
const buildRows = (stage: StageId, events: DriftEvent[], proposals: RemediationProposal[]): WorkspaceRow[] => {
  const membership = STAGE_MEMBERSHIP[stage];
  const bucket = proposals.filter((p) => membership.proposalStatuses.includes(p.status));
  const attachedIds = new Set<string>();
  const eventRows: WorkspaceRow[] = events.map((event) => {
    const attached = bucket.find((p) => p.drift_event_id === event.id) ?? null;
    if (attached) attachedIds.add(attached.id);
    return { kind: 'event', key: event.id, event, proposal: attached };
  });
  const orphanRows: WorkspaceRow[] = bucket
    .filter((p) => !attachedIds.has(p.id))
    .sort((a, b) => a.created_at.localeCompare(b.created_at))
    .map((p) => ({ kind: 'proposal', key: p.id, proposal: p }));
  const rows = [...eventRows, ...orphanRows];
  if (stage === 'needs-me') {
    rows.sort((a, b) => {
      if (a.kind !== b.kind) return a.kind === 'event' ? -1 : 1;
      if (a.kind === 'event' && b.kind === 'event') {
        const bySeverity = severityRank(a.event.severity) - severityRank(b.event.severity);
        if (bySeverity !== 0) return bySeverity;
        return a.event.detected_at.localeCompare(b.event.detected_at);
      }
      // Both rows are orphan proposals now (the kinds-equal guard above already
      // handled the event/event case) — explicit narrowing for the checker.
      if (a.kind === 'proposal' && b.kind === 'proposal') {
        return a.proposal.created_at.localeCompare(b.proposal.created_at);
      }
      return 0;
    });
  }
  return rows;
};

/** Chip copy on an event row that carries an attached proposal. */
const attachedChipLabel = (proposal: RemediationProposal): string => {
  if (proposal.status === 'drafted' || proposal.status === 'gated') {
    const total = Array.isArray(proposal.gates) ? proposal.gates.length : 0;
    const passed = (proposal.gates ?? []).filter((g) => g.verdict === 'pass').length;
    return `AI fix proposed — gates ${passed}/${total} — awaiting your approval`;
  }
  return `AI fix ${proposal.status.replace('_', ' ')}`;
};

// ---------------------------------------------------------------------------
// Sub-components
// ---------------------------------------------------------------------------

interface StageSegmentsProps {
  stage: StageId;
  onSelect: (stage: StageId) => void;
}

/** Stage selector — NO counts (server summary lands in T11; do not invent any). */
const StageSegments: React.FC<StageSegmentsProps> = ({ stage, onSelect }) => (
  <div className="flex flex-wrap items-center gap-2" data-testid="ws-stage-segments" role="tablist" aria-label="Drift stages">
    {STAGES.map((id) => (
      <button
        key={id}
        type="button"
        data-testid={`ws-stage-${id}`}
        aria-pressed={stage === id}
        onClick={() => onSelect(id)}
        className={`px-3 py-1 rounded-full text-xs font-semibold border transition max-md:min-h-[44px] max-md:px-3 max-md:py-2 ${
          stage === id
            ? 'bg-brand-primary text-white border-brand-primary'
            : 'bg-white text-slate-600 border-slate-300 hover:bg-slate-50 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-600'
        }`}
      >
        {STAGE_LABELS[id]}
      </button>
    ))}
  </div>
);

interface WorkspaceHeatStripProps {
  /** Server-computed fleet counts for the current filters (T11). NULL until loaded. */
  summary: DriftSummary | null;
  /** Independent lifecycle — 'error' degrades the strip WITHOUT touching the list. */
  summaryState: LoadState;
  /** Severities active in the filter chips — segments mirror aria-pressed. */
  activeSeverities: string[];
  onToggleSeverity: (severity: string) => void;
}

/**
 * T11 — fleet posture strip. Widths and legend counts come from the SERVER
 * summary (GET /events/summary over ALL filtered rows), never the loaded page;
 * each segment is a button toggling the severity filter (re-querying events AND
 * summary). A failed summary query hides the counts — honest degradation — while
 * the list keeps working because the two lifecycles are independent.
 */
const WorkspaceHeatStrip: React.FC<WorkspaceHeatStripProps> = ({
  summary,
  summaryState,
  activeSeverities,
  onToggleSeverity,
}) => {
  if (summaryState === 'loading' && !summary) {
    return (
      <div className="space-y-2" data-testid="ws-severity-heat-strip" role="status" aria-live="polite">
        <span className="sr-only">Loading fleet posture</span>
        <Skeleton className="h-2 w-full rounded-full" />
        <div className="flex flex-wrap gap-3">
          {SEVERITIES.map((severity) => (
            <Skeleton key={severity} className="h-3 w-20" />
          ))}
        </div>
      </div>
    );
  }
  if (summaryState === 'error' || !summary) {
    return (
      <div data-testid="ws-severity-heat-strip">
        <p className="text-xs text-slate-500 dark:text-slate-400" data-testid="ws-summary-unavailable">
          Fleet counts unavailable — the list below is still authoritative.
        </p>
      </div>
    );
  }
  const counts = summary.severity_counts;
  const denominator = Math.max(1, summary.total);
  return (
    <div className="space-y-1.5" data-testid="ws-severity-heat-strip">
      <div className="flex h-2 w-full rounded-full overflow-hidden bg-slate-200 dark:bg-slate-700">
        {SEVERITIES.map((severity) =>
          counts[severity] > 0 ? (
            <button
              key={severity}
              type="button"
              data-testid={`ws-heat-segment-${severity}`}
              aria-pressed={activeSeverities.includes(severity)}
              aria-label={`Filter by ${severity} severity — ${counts[severity]} event(s)`}
              onClick={() => onToggleSeverity(severity)}
              className={`${severityColorClass(severity)} cursor-pointer transition-opacity hover:opacity-80 ${
                activeSeverities.includes(severity) ? 'ring-2 ring-inset ring-white/80' : ''
              }`}
              style={{ width: `${(counts[severity] / denominator) * 100}%` }}
            />
          ) : null,
        )}
      </div>
      <div className="flex flex-wrap items-center gap-3">
        {SEVERITIES.map((severity) => (
          <span
            key={severity}
            data-testid={`ws-heat-legend-${severity}`}
            className="inline-flex items-center gap-1.5 text-xs capitalize text-slate-500 dark:text-slate-400"
          >
            <span aria-hidden="true" className={`h-2 w-2 rounded-full ${severityColorClass(severity)}`} />
            {severity}: {counts[severity]}
          </span>
        ))}
        <span
          data-testid="ws-awaiting-approval-count"
          className="ml-auto text-xs font-semibold text-slate-600 dark:text-slate-300"
        >
          awaiting approval: {summary.awaiting_approval_count}
        </span>
        <span
          data-testid="ws-fixed-this-week-count"
          className="text-xs font-semibold text-slate-600 dark:text-slate-300"
        >
          fixed this week: {summary.fixes_applied_this_week}
        </span>
      </div>
    </div>
  );
};

interface WorkspaceRowViewProps {
  row: WorkspaceRow;
  isCursor: boolean;
  onSelect: (key: string) => void;
}

/** One joined row: an event (with optional attached-proposal chip) or an orphan proposal. */
const WorkspaceRowView: React.FC<WorkspaceRowViewProps> = ({ row, isCursor, onSelect }) => (
  <button
    type="button"
    data-testid={`ws-row-${row.key}`}
    aria-current={isCursor ? 'true' : undefined}
    onClick={() => onSelect(row.key)}
    className={`w-full text-left p-4 flex flex-wrap items-center gap-3 hover:bg-slate-50 dark:hover:bg-slate-700/50 transition-colors ${
      isCursor ? 'bg-slate-50 dark:bg-slate-700/40 ring-2 ring-inset ring-brand-primary/60' : ''
    }`}
  >
    {row.kind === 'event' ? (
      <>
        <span
          aria-hidden="true"
          data-testid={`ws-row-dot-${row.event.id}`}
          className={`h-2.5 w-2.5 shrink-0 rounded-full ${severityColorClass(row.event.severity)}`}
        />
        <Badge variant={severityBadgeVariant(row.event.severity)}>
          <span data-testid={`ws-row-severity-${row.event.id}`}>{row.event.severity}</span>
        </Badge>
        <span className="text-sm font-semibold text-slate-900 dark:text-slate-50 w-24">
          {row.event.action ?? '—'}
        </span>
        {row.event.resource_address ? (
          <span
            className="font-mono text-xs text-slate-700 dark:text-slate-200 flex-1 truncate"
            data-testid={`ws-row-address-${row.event.id}`}
          >
            {row.event.resource_address}
          </span>
        ) : (
          <span
            className="italic text-xs text-slate-500 dark:text-slate-400 flex-1"
            data-testid={`ws-row-aggregate-${row.event.id}`}
          >
            aggregate (unattributed)
          </span>
        )}
        <span className="text-xs text-slate-500 dark:text-slate-400">{row.event.source}</span>
        <span className="text-xs text-slate-500 dark:text-slate-400">
          {localizeMoment(row.event.detected_at)}
        </span>
        <span className="text-xs text-slate-400 dark:text-slate-500" data-testid={`ws-row-age-${row.event.id}`}>
          {formatAge(row.event.detected_at)}
        </span>
        {/* BADGE THE EFFECTIVE STATUS: a snooze expires by arithmetic. */}
        <span
          className="px-2 py-0.5 rounded-full text-xs font-semibold capitalize bg-slate-100 text-slate-700 border border-slate-200 dark:bg-slate-700 dark:text-slate-200 dark:border-slate-600"
          data-testid={`ws-row-status-${row.event.id}`}
        >
          {row.event.effective_status}
        </span>
        {row.event.advisory_only && (
          <span
            className="px-2 py-0.5 rounded-full text-xs font-semibold bg-amber-100 text-amber-800 border border-amber-200"
            data-testid={`ws-row-advisory-${row.event.id}`}
          >
            simulated
          </span>
        )}
        {row.proposal && (
          <span
            data-testid={`ws-row-chip-${row.event.id}`}
            className="px-2 py-0.5 rounded-full text-xs font-semibold bg-blue-50 text-blue-700 border border-blue-200 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-900"
          >
            {attachedChipLabel(row.proposal)}
          </span>
        )}
      </>
    ) : (
      <>
        <span
          className={`shrink-0 px-2 py-0.5 rounded-full text-xs font-semibold capitalize border ${
            STATUS_PILL_CLASSES[row.proposal.status] ?? STATUS_PILL_CLASSES.drafted
          }`}
          data-testid={`ws-row-status-${row.proposal.id}`}
        >
          {row.proposal.status.replace('_', ' ')}
        </span>
        <span
          className="text-sm font-semibold text-slate-900 dark:text-slate-50 flex-1 truncate"
          data-testid={`ws-row-title-${row.proposal.id}`}
        >
          {row.proposal.title || '—'}
        </span>
        <span className="text-xs text-slate-500 dark:text-slate-400">
          {localizeMoment(row.proposal.created_at)}
        </span>
        {row.proposal.drift_event_id && (
          <span
            className="font-mono text-xs text-slate-400 dark:text-slate-500 truncate"
            data-testid={`ws-row-drift-${row.proposal.id}`}
          >
            drift {row.proposal.drift_event_id}
          </span>
        )}
      </>
    )}
  </button>
);

interface ProposalLifecycleBannerProps {
  proposal: RemediationProposal;
  /** True once the apply watch hit its deadline without a terminal status. */
  stuck: boolean;
  retryBusy: boolean;
  onRetry: () => void;
}

/**
 * T10 — apply-lifecycle narration above the proposal card. 'approved' is
 * MID-FLIGHT (Celery apply), the 30s deadline leaves an honest 'stuck' offer
 * wired to retryApply, and 'applied' is the success picture. Any other status
 * renders nothing — the card's own pill already speaks for it.
 */
const ProposalLifecycleBanner: React.FC<ProposalLifecycleBannerProps> = ({
  proposal,
  stuck,
  retryBusy,
  onRetry,
}) => {
  if (stuck) {
    return (
      <div
        role="status"
        data-testid="ws-apply-stuck"
        className="flex flex-wrap items-center gap-2 border-b border-amber-200 dark:border-amber-900 bg-amber-50 dark:bg-amber-950/30 px-4 py-2 text-xs text-amber-800 dark:text-amber-200"
      >
        <span className="font-semibold">Apply failed or stuck.</span>
        <button
          type="button"
          data-testid="ws-apply-retry"
          disabled={retryBusy}
          onClick={onRetry}
          className="rounded-md border border-amber-300 dark:border-amber-800 px-2 py-1 font-semibold hover:bg-amber-100 dark:hover:bg-amber-900/50 disabled:opacity-50 transition-colors"
        >
          {retryBusy ? 'Retrying…' : 'Retry'}
        </button>
      </div>
    );
  }
  if (proposal.status === 'approved') {
    return (
      <div
        role="status"
        data-testid="ws-applying-banner"
        className="border-b border-emerald-200 dark:border-emerald-900 bg-emerald-50 dark:bg-emerald-950/30 px-4 py-2 text-xs font-medium text-emerald-700 dark:text-emerald-300"
      >
        Approved — applying changes…
      </div>
    );
  }
  if (proposal.status === 'applied') {
    return (
      <div
        role="status"
        data-testid="ws-applied-banner"
        className="border-b border-violet-200 dark:border-slate-700 bg-violet-50 dark:bg-violet-950/30 px-4 py-2 text-xs font-medium text-violet-700 dark:text-violet-300"
      >
        Applied
      </div>
    );
  }
  return null;
};

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------

const DriftWorkspacePage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();

  // Stage derives from the URL — single source of truth (`?stage=` sync).
  const rawStage = searchParams.get('stage');
  const stage: StageId = STAGES.includes(rawStage as StageId) ? (rawStage as StageId) : 'needs-me';
  const membership = STAGE_MEMBERSHIP[stage];

  const currentProjectId = useProjectStore((state) => state.currentProjectId);

  // --- filters (all SERVER-side; stage owns status, so NO status chips here) ---
  const [severities, setSeverities] = useState<string[]>([]);
  const [source, setSource] = useState<string>('');
  const [addressTerm, setAddressTerm] = useState<string>('');
  const [debouncedAddress, setDebouncedAddress] = useState<string>('');
  const [pageSize, setPageSize] = useState<number>(PAGE_SIZES[0]);
  const [page, setPage] = useState<number>(1);
  // Manual sandbox-name override — NEVER seeded from currentProjectId (kanban t_e9c35496):
  // the backend's `workspace_id` is a SANDBOX NAME (e.g. '0335d2c1da49'), never a
  // project id — seeding it from currentProjectId sent a UUID under a name
  // predicate and matched zero rows. Deliberately not re-synced when the project
  // changes: typing must not be overwritten.
  const [workspaceId, setWorkspaceId] = useState<string>('');

  // T12 — picker options from GET /workspaces (T3). Three honest pictures:
  // loading / error / genuinely-empty — a broken picker query must not masquerade
  // as "no workspaces", and must never blank the event list.
  const [workspaceOptions, setWorkspaceOptions] = useState<DriftWorkspaceOption[]>([]);
  const [workspacesState, setWorkspacesState] = useState<LoadState>('loading');
  const [workspacesError, setWorkspacesError] = useState<string>('');
  /** T12 — Run-scan with no selection OFFERS a fleet sweep instead of firing one. */
  const [sweepOpen, setSweepOpen] = useState(false);
  /** T12 — manual sandbox entry lives behind this disclosure (default closed). */
  const [advancedOpen, setAdvancedOpen] = useState(false);

  const [events, setEvents] = useState<DriftEvent[]>([]);
  const [proposals, setProposals] = useState<RemediationProposal[]>([]);
  const [total, setTotal] = useState<number>(0);
  const [loadState, setLoadState] = useState<LoadState>('loading');
  const [loadError, setLoadError] = useState<string>('');
  const [reloadNonce, setReloadNonce] = useState(0);

  // --- T11: fleet posture summary (server-computed; replaces the client-side memo) ---
  const [summary, setSummary] = useState<DriftSummary | null>(null);
  const [summaryState, setSummaryState] = useState<LoadState>('loading');

  // --- selection: one row at a time, either kind ---
  const [selectedKind, setSelectedKind] = useState<'event' | 'proposal' | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);

  // --- proposal detail state (card is PRESENTATIONAL; page owns every fetch) ---
  const [detailProposal, setDetailProposal] = useState<RemediationProposal | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailNonce, setDetailNonce] = useState(0);
  // T14 — the per-item audit trail for whichever proposal the OPEN pane
  // belongs to. Keyed by proposal id so a selection change can never show
  // the PREVIOUS proposal's trail for one frame.
  const [timelineState, setTimelineState] = useState<{
    id: string;
    items: ProposalTimelineItem[];
    loading: boolean;
    error: string | null;
  } | null>(null);
  const [timelineNonce, setTimelineNonce] = useState(0);
  const [busyAction, setBusyAction] = useState<'approve' | 'reject' | 'rollback' | null>(null);

  /** T10 — proposal whose apply watch hit the 30s deadline without a terminal status. */
  const [applyStuckId, setApplyStuckId] = useState<string | null>(null);
  const [retryBusy, setRetryBusy] = useState(false);

  const [channelsOpen, setChannelsOpen] = useState(false);
  const [scheduleOpen, setScheduleOpen] = useState(false);
  const [scanning, setScanning] = useState(false);
  const [bulkSnoozing, setBulkSnoozing] = useState(false);
  /** Set when triage exhausts every open event: an honest 'all clear'. */
  const [inboxCleared, setInboxCleared] = useState(false);

  // --- master-detail / keyboard navigation ---
  /** At xl+ the detail lives BESIDE the list; below xl it is a slide-over. */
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

  // Address search is debounced; every other filter refetches immediately.
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedAddress(addressTerm.trim()), SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [addressTerm]);

  // T12 — the picker's source of truth: every sandbox the fleet has SEEN, scoped
  // to the active project. Refetches on project switch ONLY (house-minimal).
  useEffect(() => {
    let cancelled = false;
    setWorkspacesState('loading');
    driftService
      .listWorkspaces(currentProjectId ?? undefined)
      .then((page) => {
        if (cancelled) return;
        setWorkspaceOptions(Array.isArray(page.items) ? page.items : []);
        setWorkspacesError('');
        setWorkspacesState('ready');
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setWorkspaceOptions([]);
        setWorkspacesError(err instanceof Error ? err.message : 'unknown error');
        setWorkspacesState('error');
      });
    return () => {
      cancelled = true;
    };
  }, [currentProjectId]);

  // NOTE: no `status` here — the STAGE supplies it (STAGE_MEMBERSHIP). Project
  // AND sandbox both reach the server: the backend ANDs the predicates, so a
  // typed sandbox name narrows WITHIN the active project.
  const filters = useMemo<DriftEventFilters>(
    () => ({
      project_id: currentProjectId || undefined,
      workspace_id: workspaceId.trim() || undefined,
      source: source || undefined,
      severity: severities.length ? severities : undefined,
      resource_address: debouncedAddress || undefined,
      limit: pageSize,
      offset: (page - 1) * pageSize,
    }),
    [currentProjectId, workspaceId, source, severities, debouncedAddress, pageSize, page],
  );

  /**
   * T11 — fleet summary for the CURRENT filter set + stage. Failures degrade the
   * STRIP ALONE (summaryState='error'): a broken counts query must never
   * masquerade as a broken workspace (honesty rule). Proposal-only stages have
   * no event set to measure — no fetch. Stale-while-revalidate: prior counts
   * stay on screen until the fresh ones land.
   */
  const refreshSummary = useCallback(async () => {
    if (!membership.eventStatuses) return;
    try {
      const value = await driftService.getSummary({
        project_id: filters.project_id,
        workspace_id: filters.workspace_id,
        source: filters.source,
        severity: filters.severity,
        resource_address: filters.resource_address,
        status: membership.eventStatuses,
      });
      setSummary(value);
      setSummaryState('ready');
    } catch {
      setSummary(null);
      setSummaryState('error');
    }
  }, [filters, membership]);

  /**
   * One load per stage/filter change: events (when the stage has an event set,
   * filtered by the stage's statuses) + ALL proposals for the active project
   * (single unfiltered fetch, bucketed client-side by buildRows). Either failure
   * surfaces as the ERROR picture — never an empty list (honesty rule).
   */
  const loadWorkspace = useCallback(async () => {
    setLoadState('loading');
    setLoadError('');
    void refreshSummary();
    try {
      const [eventPage, proposalRows] = await Promise.all([
        membership.eventStatuses
          ? driftService.listEvents({ ...filters, status: membership.eventStatuses })
          : Promise.resolve(null),
        listProposals(undefined, currentProjectId ?? undefined),
      ]);
      setEvents(Array.isArray(eventPage?.items) ? eventPage.items : []);
      setTotal(Number(eventPage?.total ?? 0));
      setProposals(Array.isArray(proposalRows) ? proposalRows : []);
      setLoadState('ready');
    } catch (err) {
      const message = err instanceof Error ? err.message : 'unknown error';
      setLoadError(message);
      setEvents([]);
      setProposals([]);
      setTotal(0);
      setLoadState('error');
    }
  }, [filters, membership, currentProjectId, refreshSummary]);

  useEffect(() => {
    void loadWorkspace();
  }, [loadWorkspace, reloadNonce]);

  // Reset to the first page whenever a filter or stage changes, or page 7 of the
  // OLD filter would render as an inexplicably empty page of the new one.
  useEffect(() => {
    setPage(1);
  }, [currentProjectId, workspaceId, source, severities, debouncedAddress, pageSize, stage]);

  const rows = useMemo(() => buildRows(stage, events, proposals), [stage, events, proposals]);

  const selectedEvent = useMemo(
    () => (selectedKind === 'event' ? events.find((e) => e.id === selectedId) ?? null : null),
    [selectedKind, events, selectedId],
  );
  // Attached proposal for the open event, when it is already loaded (no extra
  // fetch in T6; the full in-place morph is T7).
  const attachedProposal = useMemo(() => {
    if (!selectedEvent) return null;
    return (
      proposals.find(
        (p) =>
          p.drift_event_id === selectedEvent.id &&
          STAGE_MEMBERSHIP[stage].proposalStatuses.includes(p.status),
      ) ?? null
    );
  }, [selectedEvent, proposals, stage]);

  /** Selection resets the 'all clear' banner and drags the keyboard cursor along. */
  const selectRow = (kind: 'event' | 'proposal', key: string) => {
    setSelectedKind(kind);
    setSelectedId(key);
    setCursorId(key);
    setInboxCleared(false);
  };

  const closeDetail = () => {
    setSelectedKind(null);
    setSelectedId(null);
    const hadParam = searchParams.get('event') || searchParams.get('proposal');
    if (hadParam) {
      const next = new URLSearchParams(searchParams);
      next.delete('event');
      next.delete('proposal');
      setSearchParams(next, { replace: true });
    }
  };

  const setStage = (next: StageId) => {
    const params = new URLSearchParams(searchParams);
    params.set('stage', next);
    setSearchParams(params, { replace: true });
  };

  // T7 handoff — close the loop IN PLACE: select the freshly commissioned
  // proposal via ?proposal=<id> so the SAME pane morphs to the review card
  // (the deep-link effect above selects and mounts it). NEVER navigate away.
  const focusCommissionedProposal = (proposal: RemediationProposal) => {
    const next = new URLSearchParams(searchParams);
    next.set('proposal', proposal.id);
    next.delete('event');
    setSearchParams(next, { replace: true });
    void refreshSummary(); // a fresh drafted proposal moves the awaiting-approval count.
  };

  // Deep link (?event=<id>) — the bell's arrival point. The announced event may
  // not be on the current page/stage, so it is fetched by id when it is not among
  // the loaded rows.
  useEffect(() => {
    const requested = searchParams.get('event');
    if (!requested) return;
    setSelectedKind('event');
    setSelectedId(requested);
    setCursorId(requested);
    if (events.some((event) => event.id === requested)) return;
    let cancelled = false;
    driftService
      .getEvent(requested)
      .then((event) => {
        if (!cancelled) setEvents((previous) => [event, ...previous.filter((row) => row.id !== event.id)]);
      })
      .catch((err) => {
        console.debug('[drift-workspace] deep-linked event could not be loaded:', err);
      });
    return () => {
      cancelled = true;
    };
    // `loadState` is a dep so the prepend RE-RUNS once the page load settles —
    // otherwise loadWorkspace's setEvents would clobber the fetched event.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams, loadState]);

  // Deep link (?proposal=<id>) — same arrival pattern; the requested proposal may
  // sit outside the stage's bucket, so it is fetched by id when not loaded.
  useEffect(() => {
    const requested = searchParams.get('proposal');
    if (!requested) return;
    setSelectedKind('proposal');
    setSelectedId(requested);
    setCursorId(requested);
    if (proposals.some((proposal) => proposal.id === requested)) return;
    let cancelled = false;
    getProposal(requested)
      .then((proposal) => {
        if (!cancelled) {
          setProposals((previous) => [proposal, ...previous.filter((row) => row.id !== proposal.id)]);
        }
      })
      .catch((err) => {
        console.debug('[drift-workspace] deep-linked proposal could not be loaded:', err);
      });
    return () => {
      cancelled = true;
    };
    // `loadState` is a dep for the same clobber-guard as the event deep link.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams, loadState]);

  // Detail fetch — keyed by selection; re-runs on manual refresh of the pane.
  useEffect(() => {
    if (selectedKind !== 'proposal' || !selectedId) {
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
  }, [selectedKind, selectedId, detailNonce]);

  // T14 — the audit trail keys off whichever proposal the OPEN pane belongs
  // to: the selected proposal itself, or the proposal attached to the
  // selected event (client-side join — same limitation as the attached card).
  const timelineTargetId =
    selectedKind === 'proposal' && detailProposal
      ? detailProposal.id
      : selectedKind === 'event' && attachedProposal
        ? attachedProposal.id
        : null;

  useEffect(() => {
    if (!timelineTargetId) {
      setTimelineState(null);
      return;
    }
    let cancelled = false;
    setTimelineState({ id: timelineTargetId, items: [], loading: true, error: null });
    getProposalTimeline(timelineTargetId)
      .then((items) => {
        if (cancelled) return;
        setTimelineState({ id: timelineTargetId, items, loading: false, error: null });
      })
      .catch((err) => {
        if (cancelled) return;
        setTimelineState({
          id: timelineTargetId,
          items: [],
          loading: false,
          error: err instanceof Error ? err.message : 'unknown error',
        });
      });
    return () => {
      cancelled = true;
    };
  }, [timelineTargetId, timelineNonce]);

  const timeline = timelineState && timelineState.id === timelineTargetId ? timelineState : null;
  const timelineItems = timeline?.items ?? [];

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
    setApplyStuckId(null);
  }, [selectedId, stopLifecyclePolling]);

  /** Patch the list row AND the open detail from one authoritative proposal. */
  const patchProposal = useCallback((updated: RemediationProposal) => {
    setProposals((previous) => previous.map((row) => (row.id === updated.id ? updated : row)));
    setDetailProposal((previous) => (previous && previous.id === updated.id ? updated : previous));
    setTimelineNonce((nonce) => nonce + 1); // T14: a status move means new audit rows.
  }, []);

  const startLifecyclePolling = useCallback(
    (proposalId: string) => {
      stopLifecyclePolling();
      setApplyStuckId(null); // T10: a fresh watch clears any stale stuck offer.
      const startedAt = Date.now();
      const tick = async () => {
        try {
          const fresh = await getProposal(proposalId);
          patchProposal(fresh);
          if (isTerminal(fresh.status)) {
            stopLifecyclePolling();
            void loadWorkspace();
            return;
          }
        } catch {
          // A transient poll failure must not kill the watch — the deadline below
          // still bounds the wait, and the Refresh button remains available.
        }
        if (Date.now() - startedAt >= PROPOSAL_POLL_TIMEOUT_MS) {
          stopLifecyclePolling();
          // T10 — the deadline is an ANSWER, not a shrug: leave the retry verb
          // on screen instead of a generic "press Refresh" shrug.
          setApplyStuckId(proposalId);
          toast('Apply did not finish within 30s — retry it from the proposal pane.');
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
    [loadWorkspace, patchProposal, stopLifecyclePolling],
  );

  // Keep the j/k cursor meaningful: fall back to the selection, then the first row.
  useEffect(() => {
    if (cursorId && rows.some((row) => row.key === cursorId)) return;
    setCursorId(selectedId ?? rows[0]?.key ?? null);
  }, [rows, selectedId, cursorId]);

  // Scroll the cursor row into view (guarded: bare jsdom lacks scrollIntoView).
  useEffect(() => {
    if (!cursorId) return;
    const node = document.querySelector(`[data-testid="ws-row-${cursorId}"]`);
    if (node && typeof (node as HTMLElement).scrollIntoView === 'function') {
      (node as HTMLElement).scrollIntoView({ block: 'nearest' });
    }
  }, [cursorId]);

  // KEYBOARD NAVIGATION: j/k move the cursor, Enter opens, Escape closes.
  // Typing in a field must NEVER be hijacked — inputs keep their letters.
  useEffect(() => {
    const onKeyDown = (keyboardEvent: KeyboardEvent) => {
      const target = keyboardEvent.target as HTMLElement | null;
      if (target) {
        const tag = target.tagName;
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable) return;
      }
      if (keyboardEvent.metaKey || keyboardEvent.ctrlKey || keyboardEvent.altKey) return;
      if (keyboardEvent.key === 'j' || keyboardEvent.key === 'k') {
        if (rows.length === 0) return;
        keyboardEvent.preventDefault();
        setCursorId((previous) => {
          const currentIndex = previous ? rows.findIndex((row) => row.key === previous) : -1;
          const delta = keyboardEvent.key === 'j' ? 1 : -1;
          const nextIndex = Math.min(rows.length - 1, Math.max(0, currentIndex + delta));
          return rows[nextIndex]?.key ?? previous;
        });
      } else if (keyboardEvent.key === 'Enter') {
        const cursorRow = rows.find((row) => row.key === cursorId);
        if (cursorRow) selectRow(cursorRow.kind, cursorRow.key);
      } else if (keyboardEvent.key === 'Escape') {
        closeDetail();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rows, cursorId, searchParams]);

  // --- triage / bulk / scan handlers (DriftInboxPage grammar, no behaviour change) ---

  /** Low-severity events the bulk action would touch (settled/snoozed ones are skipped). */
  const lowUnresolved = useMemo(
    () =>
      events.filter(
        (event) =>
          event.severity === 'low' &&
          event.effective_status !== 'resolved' &&
          event.effective_status !== 'snoozed',
      ),
    [events],
  );

  /**
   * AUTO-ADVANCE after a successful triage: jump to the NEXT event still 'open'
   * (forward first, then wrap). When none remain, say so honestly instead of
   * leaving the operator staring at a dead panel.
   */
  const advanceAfterTriage = (triagedId: string) => {
    const currentIndex = events.findIndex((row) => row.id === triagedId);
    const ordered = [...events.slice(currentIndex + 1), ...events.slice(0, Math.max(currentIndex, 0))];
    const next = ordered.find((row) => row.effective_status === 'open');
    if (next) {
      setInboxCleared(false);
      setSelectedKind('event');
      setSelectedId(next.id);
      setCursorId(next.id);
    } else {
      closeDetail();
      setInboxCleared(true);
    }
  };

  const patchEvent = (updated: DriftEvent) => {
    setEvents((previous) => previous.map((row) => (row.id === updated.id ? updated : row)));
  };

  /** Shared triage plumbing: call, toast, patch, and honour the 409 refusal. */
  const triage = async (
    label: string,
    action: () => Promise<DriftEvent>,
    eventId: string,
  ): Promise<boolean> => {
    try {
      const updated = await action();
      patchEvent(updated);
      toast.success(`${label} — event ${eventId.slice(0, 8)} is now '${updated.effective_status}'.`);
      // AUTO-ADVANCE: the triaged event is settled; move the operator onward.
      advanceAfterTriage(eventId);
      void refreshSummary(); // T11 — status counts moved.
      return true;
    } catch (err) {
      const message = err instanceof Error ? err.message : 'unknown error';
      // 409 DRIFT_EVENT_ALREADY_RESOLVED: somebody else settled it while we looked.
      if (/already/i.test(message) || /resolved/i.test(message)) {
        toast.error(`That event is already resolved — refreshing the inbox.`);
        void loadWorkspace();
      } else {
        toast.error(message);
      }
      return false;
    }
  };

  const handleAck = (event: DriftEvent) =>
    triage('Acknowledged', () => driftService.ackEvent(event.id), event.id);

  const handleSnooze = (event: DriftEvent, hours: number) =>
    triage(`Snoozed ${hours}h`, () => driftService.snoozeEvent(event.id, hours), event.id);

  const handleResolve = (event: DriftEvent, note: string) =>
    triage('Resolved', () => driftService.resolveEvent(event.id, note), event.id);

  const handleAccept = (event: DriftEvent, note: string) =>
    triage('Accepted', () => driftService.acceptEvent(event.id, note), event.id);

  /** BULK ACTION: snooze every low-severity unresolved event in ONE gesture. */
  const handleSnoozeAllLow = async () => {
    if (lowUnresolved.length === 0) {
      toast.error('No low-severity events to snooze.');
      return;
    }
    const confirmed = window.confirm(
      `Snooze all ${lowUnresolved.length} low-severity event(s) for ${SNOOZE_PRESETS[1]} hours?`,
    );
    if (!confirmed) return;
    setBulkSnoozing(true);
    let succeeded = 0;
    let failed = 0;
    for (const event of lowUnresolved) {
      try {
        patchEvent(await driftService.snoozeEvent(event.id, SNOOZE_PRESETS[1]));
        succeeded += 1;
      } catch {
        failed += 1;
      }
    }
    setBulkSnoozing(false);
    if (succeeded > 0) {
      toast.success(`Snoozed ${succeeded} low-severity event(s) for ${SNOOZE_PRESETS[1]}h.`);
      void refreshSummary();
    }
    if (failed > 0) {
      toast.error(`${failed} event(s) could not be snoozed.`);
    }
  };

  /** T12 — one-click scan: the SELECTED workspace, or an offered fleet sweep.
   *  Payloads stay EXACT ({workspace_id}) / ({all:true}) — the backend labels
   *  single scans with project_id but the sweep is fleet-wide by design. */
  const executeScan = async (payload: TriggerScanRequest) => {
    setScanning(true);
    try {
      const result = await driftService.triggerScan(payload);
      toast.success(`Scan queued (${result.enqueued}) on the '${result.queue}' queue.`);
      window.setTimeout(() => setReloadNonce((nonce) => nonce + 1), 1500);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not queue the drift scan.');
    } finally {
      setScanning(false);
    }
  };

  const handleRunScan = () => {
    const target = workspaceId.trim();
    if (target) {
      void executeScan({ workspace_id: target });
      return;
    }
    if (currentProjectId) {
      // Nothing selected: OFFER the sweep — a fleet-wide probe is never a surprise.
      setSweepOpen(true);
      return;
    }
    toast.error('Select a workspace to scan — the fleet sweep needs an active project.');
  };

  const toggleSeverity = (severity: string) =>
    setSeverities((previous) =>
      previous.includes(severity) ? previous.filter((item) => item !== severity) : [...previous, severity],
    );

  const hasActiveFilters =
    Boolean(workspaceId.trim()) ||
    severities.length > 0 ||
    Boolean(source) ||
    Boolean(addressTerm.trim());

  const clearFilters = () => {
    setWorkspaceId('');
    setSeverities([]);
    setSource('');
    setAddressTerm('');
  };

  // --- proposal actions: honest toasts, no fake success -----------------------
  // `proposalId` overrides the selected row so the ATTACHED-proposal card inside
  // an event detail can decide its own proposal (selectedId is the EVENT there).
  const handleApprove = async (comment?: string, proposalId?: string | null) => {
    const target = proposalId ?? selectedId;
    if (!target) return;
    setBusyAction('approve');
    try {
      const envelope = await approveProposal(target, comment);
      patchProposal(envelope.item);
      toast.success(`Approved — proposal ${target.slice(0, 8)} is now '${envelope.item.status}'.`);
      if (isTerminal(envelope.item.status)) {
        void loadWorkspace();
      } else {
        // Apply runs through Celery: watch the lifecycle until it lands or times out.
        startLifecyclePolling(target);
        void refreshSummary(); // awaiting-approval drops once the draft leaves drafted|gated.
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not approve the proposal.');
    } finally {
      setBusyAction(null);
    }
  };

  const handleReject = async (reason?: string, proposalId?: string | null) => {
    const target = proposalId ?? selectedId;
    if (!target) return;
    setBusyAction('reject');
    try {
      const envelope = await rejectProposal(target, reason);
      patchProposal(envelope.item);
      toast.success(`Rejected — proposal ${target.slice(0, 8)} is now '${envelope.item.status}'.`);
      void loadWorkspace();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not reject the proposal.');
    } finally {
      setBusyAction(null);
    }
  };

  const handleRollback = async (proposalId?: string | null) => {
    const target = proposalId ?? selectedId;
    if (!target) return;
    setBusyAction('rollback');
    try {
      const envelope = await rollbackProposal(target);
      patchProposal(envelope.item);
      toast.success(`Rolled back — proposal ${target.slice(0, 8)} is now '${envelope.item.status}'.`);
      void loadWorkspace();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not roll back the proposal.');
    } finally {
      setBusyAction(null);
    }
  };

  /** T10 — re-queue the apply for a stuck 'approved' proposal (T2 endpoint), then
   *  resume the lifecycle watch. A broker refusal (apply_queued:false) is DISCLOSED,
   *  not swallowed: the banner stays and the proposal remains retryable. */
  const handleRetryApply = async (proposalId: string) => {
    setRetryBusy(true);
    try {
      const envelope = await retryApply(proposalId);
      patchProposal(envelope.item);
      if (envelope.apply_queued === false) {
        toast.error(
          "Apply could not be re-queued — the proposal stays 'approved' and remains retryable.",
        );
        return;
      }
      toast.success(`Apply re-queued — watching proposal ${proposalId.slice(0, 8)}.`);
      // Clears applyStuckId and restarts the 30s watch.
      startLifecyclePolling(proposalId);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not retry the apply.');
    } finally {
      setRetryBusy(false);
    }
  };

  const handleRefresh = () => {
    setReloadNonce((nonce) => nonce + 1);
    setDetailNonce((nonce) => nonce + 1);
  };

  // The shared wiring for whichever RemediationProposalCard instance is mounted.
  const proposalCardProps = {
    currentUserRole,
    isEmergencyApprover: false,
    busy: busyAction,
    onApprove: () => void handleApprove(),
    onReject: (reason?: string) => void handleReject(reason),
    onRollback: () => void handleRollback(),
    // T7 handoff — the card's `drift <id>` provenance fact jumps BACK to the
    // originating event row via ?event=<id> (the deep-link effect selects it;
    // the proposal param is cleared so exactly one pane owns the selection).
    onDriftEventClick: (driftEventId: string) => {
      const next = new URLSearchParams(searchParams);
      next.set('event', driftEventId);
      next.delete('proposal');
      setSearchParams(next, { replace: true });
    },
  };

  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  return (
    <div className="space-y-6" data-testid="ws-page">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold text-slate-900 dark:text-slate-50">Drift</h1>
          <p className="mt-1 text-slate-600 dark:text-slate-300">
            What the fleet actually looks like versus what the code says it should — and the fixes
            waiting on your decision.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="secondary"
            size="sm"
            data-testid="ws-snooze-all-low"
            isLoading={bulkSnoozing}
            disabled={lowUnresolved.length === 0}
            title={
              lowUnresolved.length === 0
                ? 'No low-severity events waiting.'
                : `Snooze ${lowUnresolved.length} low-severity event(s) for ${SNOOZE_PRESETS[1]}h`
            }
            onClick={() => void handleSnoozeAllLow()}
          >
            Snooze all low
          </Button>
          <Button variant="secondary" size="sm" data-testid="ws-run-scan" isLoading={scanning} onClick={handleRunScan}>
            <RefreshCw className="mr-2 h-4 w-4" />
            Run scan
          </Button>
          <Button variant="secondary" size="sm" data-testid="ws-refresh" onClick={handleRefresh}>
            <RefreshCw className="mr-2 h-4 w-4" />
            Refresh
          </Button>
          <Button
            variant="secondary"
            size="sm"
            data-testid="ws-alert-channels"
            onClick={() => setChannelsOpen(true)}
          >
            <BellRing className="mr-2 h-4 w-4" />
            Alert channels
          </Button>
          <Button
            variant="secondary"
            size="sm"
            data-testid="ws-monitoring-schedule"
            onClick={() => setScheduleOpen(true)}
          >
            <CalendarClock className="mr-2 h-4 w-4" />
            Monitoring schedule
          </Button>
        </div>
      </div>

      {/* STAGE SEGMENTS — the lifecycle slice; ?stage= is the single source of truth. */}
      <StageSegments stage={stage} onSelect={setStage} />

      {/* T11 — POSTURE STRIP: server-computed fleet counts (GET /events/summary) ride the
          current filters + stage; segments toggle the severity filter. Only when the stage
          HAS an event set to measure — proposal-only stages have none. */}
      {membership.eventStatuses !== null && (
        <WorkspaceHeatStrip
          summary={summary}
          summaryState={summaryState}
          activeSeverities={severities}
          onToggleSeverity={toggleSeverity}
        />
      )}

      {/* The honest 'all clear' after triage exhausts the open queue. */}
      {inboxCleared && (
        <div
          className="rounded-lg border border-emerald-300 bg-emerald-50 px-4 py-3 text-sm font-medium text-emerald-700 dark:border-emerald-700 dark:bg-emerald-900/30 dark:text-emerald-300"
          role="status"
          data-testid="ws-inbox-cleared"
        >
          ✓ Inbox triaged — no open events remain under these filters.
        </div>
      )}

      {/* MASTER–DETAIL SPLIT at xl+: list LEFT (xl:w-96), detail RIGHT. Below
          xl the grid collapses to one column and the slide-over owns detail. */}
      <div className="grid gap-6 xl:grid-cols-[auto_1fr] items-start">
        {/* Filters — every predicate goes to the SERVER */}
        <Card padding="none" className="xl:w-96" data-testid="ws-filter-card">
          <div className="p-4 border-b border-slate-200 dark:border-slate-600 space-y-4">
            <div className="flex flex-wrap gap-4 items-end">
              <div className="flex-1 min-w-[200px]">
                <Select
                  id="ws-workspace-select"
                  label="Workspace"
                  data-testid="ws-workspace-select"
                  value={workspaceId}
                  onChange={(event) => setWorkspaceId(event.target.value)}
                  disabled={workspacesState !== 'ready' || workspaceOptions.length === 0}
                >
                  <option value="">{workspacesState === 'loading' ? 'Loading workspaces…' : 'All workspaces'}</option>
                  {/* Honest controlled select: a manual/stale value that matches no option
                      still shows as selected — marked, never silently dropped. */}
                  {workspaceId.trim() !== '' &&
                    !workspaceOptions.some((option) => option.workspace_id === workspaceId.trim()) && (
                      <option value={workspaceId}>{`${workspaceId.trim()} (manual)`}</option>
                    )}
                  {workspaceOptions.map((option) => (
                    <option key={option.workspace_id} value={option.workspace_id}>
                      {option.event_count > 0
                        ? `${option.workspace_id} — ${option.event_count} event${option.event_count === 1 ? '' : 's'}`
                        : `${option.workspace_id} — scanned`}
                    </option>
                  ))}
                </Select>
                {workspacesState === 'error' && (
                  <p className="mt-1 text-xs text-status-failed dark:text-red-400" data-testid="ws-workspaces-error">
                    Couldn't load workspaces ({workspacesError}) — type a sandbox name under Advanced.
                  </p>
                )}
                {workspacesState === 'ready' && workspaceOptions.length === 0 && (
                  <p className="mt-1 text-xs text-slate-500 dark:text-slate-400" data-testid="ws-workspaces-empty">
                    No workspaces seen yet — run a scan to populate the fleet.
                  </p>
                )}
              </div>

              <div className="flex-1 min-w-[200px]">
                <label
                  htmlFor="ws-address"
                  className="block text-sm font-medium text-slate-700 dark:text-slate-300 mb-1.5"
                >
                  Resource address
                </label>
                <input
                  id="ws-address"
                  data-testid="ws-address-input"
                  value={addressTerm}
                  onChange={(event) => setAddressTerm(event.target.value)}
                  placeholder="substring match, e.g. aws_instance"
                  className="w-full bg-white border border-slate-300 rounded-lg py-2 px-3 text-slate-900 dark:text-slate-50 dark:bg-slate-800 dark:border-slate-600 focus:outline-none focus:ring-2 focus:ring-brand-primary sm:text-sm"
                />
              </div>

              <div className="min-w-[160px]">
                <Select
                  label="Source"
                  data-testid="ws-source-select"
                  value={source}
                  onChange={(event) => setSource(event.target.value)}
                >
                  {SOURCES.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </Select>
              </div>
            </div>

            {/* T12 — manual entry survives behind a disclosure: the picker is the happy
                path, the free-text box is the escape hatch (and the error-path fallback). */}
            <div>
              <button
                type="button"
                data-testid="ws-advanced-toggle"
                aria-expanded={advancedOpen}
                onClick={() => setAdvancedOpen((open) => !open)}
                className="inline-flex items-center gap-1 text-xs font-semibold uppercase tracking-wider text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200"
              >
                <ChevronDown className={`h-3.5 w-3.5 transition-transform ${advancedOpen ? 'rotate-180' : ''}`} />
                Advanced
              </button>
              {advancedOpen && (
                <div className="mt-2">
                  <label
                    htmlFor="ws-workspace"
                    className="block text-sm font-medium text-slate-700 dark:text-slate-300 mb-1.5"
                  >
                    Manual sandbox name
                  </label>
                  <input
                    id="ws-workspace"
                    data-testid="ws-workspace-input"
                    value={workspaceId}
                    onChange={(event) => setWorkspaceId(event.target.value)}
                    placeholder="sandbox name (e.g. 0335d2c1da49)"
                    className="w-full bg-white border border-slate-300 rounded-lg py-2 px-3 text-slate-900 dark:text-slate-50 dark:bg-slate-800 dark:border-slate-600 focus:outline-none focus:ring-2 focus:ring-brand-primary sm:text-sm"
                  />
                </div>
              )}
            </div>

            {/* Severity chips */}
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                Severity
              </span>
              {SEVERITIES.map((severity) => (
                <button
                  key={severity}
                  type="button"
                  aria-pressed={severities.includes(severity)}
                  data-testid={`ws-severity-${severity}`}
                  onClick={() => toggleSeverity(severity)}
                  className={`px-3 py-1 rounded-full text-xs font-semibold capitalize border transition max-md:min-h-[44px] max-md:px-3 max-md:py-2 ${
                    severities.includes(severity)
                      ? 'bg-brand-primary text-white border-brand-primary'
                      : 'bg-white text-slate-600 border-slate-300 hover:bg-slate-50 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-600'
                  }`}
                >
                  {severity}
                </button>
              ))}

              {hasActiveFilters && (
                <Button
                  variant="ghost"
                  size="sm"
                  data-testid="ws-clear-filters"
                  onClick={clearFilters}
                  className="ml-auto"
                >
                  <X className="mr-1 h-3.5 w-3.5" />
                  Clear filters
                </Button>
              )}
            </div>
          </div>

          {/* LOADING / ERROR / EMPTY / ROWS are four different pictures */}
          <div className="divide-y divide-slate-200 dark:divide-slate-600">
            {loadState === 'loading' ? (
              <div
                className="p-6 space-y-4"
                data-testid="ws-loading-state"
                role="status"
                aria-live="polite"
              >
                <span className="sr-only">Loading drift workspace</span>
                {[0, 1, 2].map((row) => (
                  <div key={row} className="flex items-center gap-3">
                    <Skeleton className="h-6 w-24 rounded-full" />
                    <Skeleton className="h-4 flex-1" />
                    <Skeleton className="h-4 w-28" />
                  </div>
                ))}
              </div>
            ) : loadState === 'error' ? (
              <div className="p-8 text-center space-y-3" data-testid="ws-error-state" role="alert">
                <p className="text-sm font-semibold text-red-600 dark:text-red-400">
                  Couldn&apos;t load the drift workspace ({loadError}).
                </p>
                <p className="text-sm text-slate-500 dark:text-slate-400">
                  Whether anything drifted is UNKNOWN right now — that is not the same as &ldquo;nothing
                  drifted&rdquo;.
                </p>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="ws-retry-button"
                  onClick={() => setReloadNonce((nonce) => nonce + 1)}
                >
                  Retry
                </Button>
              </div>
            ) : rows.length === 0 ? (
              <div className="p-12 text-center space-y-3" data-testid="ws-empty-state">
                {membership.eventStatuses === null ? (
                  <ClipboardCheck className="mx-auto h-8 w-8 text-slate-400" />
                ) : (
                  <Radar className="mx-auto h-8 w-8 text-slate-400" />
                )}
                <p className="text-base font-semibold text-slate-700 dark:text-slate-300">
                  No drift findings match this stage
                </p>
                <p className="text-sm text-slate-500 dark:text-slate-400">
                  Either the fleet matches the code, or nothing has been scanned yet.
                </p>
              </div>
            ) : (
              rows.map((row) => (
                <WorkspaceRowView
                  key={row.key}
                  row={row}
                  isCursor={cursorId === row.key}
                  onSelect={(key) => selectRow(row.kind, key)}
                />
              ))
            )}
          </div>

          {/* Pagination — server-owned totals */}
          {loadState === 'ready' && total > 0 && (
            <div
              className="px-4 py-3 border-t border-slate-200 dark:border-slate-600 flex flex-wrap items-center justify-between gap-3"
              data-testid="ws-pagination"
            >
              <div className="flex items-center gap-2 text-sm text-slate-600 dark:text-slate-300">
                <label htmlFor="ws-page-size">Per page</label>
                <select
                  id="ws-page-size"
                  data-testid="ws-page-size"
                  value={pageSize}
                  onChange={(event) => setPageSize(Number(event.target.value))}
                  className="bg-white border border-slate-300 rounded-md py-1 px-2 text-sm dark:bg-slate-800 dark:border-slate-600"
                >
                  {PAGE_SIZES.map((size) => (
                    <option key={size} value={size}>
                      {size}
                    </option>
                  ))}
                </select>
                <span data-testid="ws-total-count">{total} event(s)</span>
              </div>
              <div className="flex items-center gap-2">
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="ws-prev-page"
                  disabled={page <= 1}
                  onClick={() => setPage((current) => Math.max(1, current - 1))}
                >
                  Previous
                </Button>
                <span className="text-sm text-slate-600 dark:text-slate-300" data-testid="ws-page-indicator">
                  Page {page} of {totalPages}
                </span>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="ws-next-page"
                  disabled={page >= totalPages}
                  onClick={() => setPage((current) => Math.min(totalPages, current + 1))}
                >
                  Next
                </Button>
              </div>
            </div>
          )}
        </Card>

        {/* RIGHT COLUMN (xl+): inline detail beside the list. Below xl this
            column stays hidden and the slide-over carries the detail instead. */}
        <div className="hidden xl:block min-w-0" data-testid="ws-detail-column">
          {selectedKind === 'event' && selectedEvent && isWideScreen ? (
            <>
              <WorkspaceEventDetailPanel
                variant="inline"
                event={selectedEvent}
                onClose={closeDetail}
                onAck={handleAck}
                onSnooze={handleSnooze}
                onResolve={handleResolve}
                onAccept={handleAccept}
                onProposalCommissioned={focusCommissionedProposal}
                attachedTimeline={timelineItems}
                attachedTimelineError={timeline?.error ?? null}
              />
              {/* OQ-6: the attached proposal card renders in the SAME column,
                  directly after the panel (single scroll) when already loaded. */}
              {attachedProposal && (
                <div className="mt-4" data-testid="ws-attached-proposal-card">
                  <ProposalLifecycleBanner
                    proposal={attachedProposal}
                    stuck={applyStuckId === attachedProposal.id}
                    retryBusy={retryBusy}
                    onRetry={() => void handleRetryApply(attachedProposal.id)}
                  />
                  <RemediationProposalCard
                    proposal={attachedProposal}
                    {...proposalCardProps}
                    onApprove={() => void handleApprove(undefined, attachedProposal.id)}
                    onReject={(reason) => void handleReject(reason, attachedProposal.id)}
                    onRollback={() => void handleRollback(attachedProposal.id)}
                  />
                </div>
              )}
            </>
          ) : selectedKind === 'proposal' && isWideScreen ? (
            <div
              className="rounded-xl border border-slate-200 dark:border-slate-700 shadow-sm"
              data-testid="ws-proposal-detail"
            >
              {detailProposal && (
                <ProposalLifecycleBanner
                  proposal={detailProposal}
                  stuck={applyStuckId === detailProposal.id}
                  retryBusy={retryBusy}
                  onRetry={() => void handleRetryApply(detailProposal.id)}
                />
              )}
              <RemediationProposalCard
                proposal={detailLoading ? null : detailProposal}
                error={detailError}
                {...proposalCardProps}
              />
              <div className="mt-4 border-t border-slate-200 dark:border-slate-700 pt-4" data-testid="ws-proposal-timeline">
                <LifecycleTimeline
                  entries={auditItemsToEntries(timelineItems)}
                  loading={timeline?.loading ?? false}
                  error={timeline?.error ?? null}
                  title="Lifecycle"
                />
              </div>
            </div>
          ) : (
            <p
              className="p-6 text-sm text-slate-400 dark:text-slate-500"
              data-testid="ws-detail-placeholder"
            >
              Select a finding (or press j / k, then Enter) to inspect its diff, gates and
              decision controls.
            </p>
          )}
        </div>
      </div>

      {/* TRENDS + SHADOW-INFRA sections — additive below the master–detail grid. */}
      <DriftTrendsSection projectId={currentProjectId ?? undefined} />
      <ShadowInfraSection />

      {/* Below xl the detail remains a slide-over — one screen, one job.
          Exactly one shape mounts at a time. */}
      {selectedKind === 'event' && selectedEvent && !isWideScreen && (
        <WorkspaceEventDetailPanel
          variant="overlay"
          event={selectedEvent}
          onClose={closeDetail}
          onAck={handleAck}
          onSnooze={handleSnooze}
          onResolve={handleResolve}
          onAccept={handleAccept}
          onProposalCommissioned={focusCommissionedProposal}
          attachedTimeline={timelineItems}
          attachedTimelineError={timeline?.error ?? null}
        />
      )}
      {selectedKind === 'proposal' && !isWideScreen && (
        <div
          className="fixed inset-0 bg-black/60 z-40 transition-opacity"
          data-testid="ws-detail-overlay"
          onClick={closeDetail}
        >
          <div
            className="fixed inset-y-0 right-0 w-full max-w-3xl bg-white dark:bg-slate-900 z-50 shadow-2xl overflow-y-auto p-4"
            onClick={(mouseEvent) => mouseEvent.stopPropagation()}
          >
            <div className="flex justify-end mb-2">
              <button
                type="button"
                onClick={closeDetail}
                data-testid="ws-detail-close"
                aria-label="Close proposal detail"
                className="p-2 rounded-full text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 focus:outline-none focus:ring-2 focus:ring-brand-primary"
              >
                <X className="h-5 w-5" />
              </button>
            </div>
            <div data-testid="ws-proposal-detail">
              {detailProposal && (
                <ProposalLifecycleBanner
                  proposal={detailProposal}
                  stuck={applyStuckId === detailProposal.id}
                  retryBusy={retryBusy}
                  onRetry={() => void handleRetryApply(detailProposal.id)}
                />
              )}
              <RemediationProposalCard
                proposal={detailLoading ? null : detailProposal}
                error={detailError}
                {...proposalCardProps}
              />
              <div className="mt-4 border-t border-slate-200 dark:border-slate-700 pt-4" data-testid="ws-proposal-timeline">
                <LifecycleTimeline
                  entries={auditItemsToEntries(timelineItems)}
                  loading={timeline?.loading ?? false}
                  error={timeline?.error ?? null}
                  title="Lifecycle"
                />
              </div>
            </div>
          </div>
        </div>
      )}

      {channelsOpen && (
        <DriftAlertChannelsPanel
          workspaceId={workspaceId.trim()}
          onClose={() => setChannelsOpen(false)}
        />
      )}

      {scheduleOpen && (
        <MonitoringSchedulesPanel
          projectId={currentProjectId ?? ''}
          onClose={() => setScheduleOpen(false)}
        />
      )}

      {/* T12 — the sweep offer. HONEST COPY: the backend sweep is FLEET-WIDE
          (drift_scan_all takes no project), so the dialog must not imply scoping. */}
      <ConfirmDialog
        isOpen={sweepOpen}
        onClose={() => setSweepOpen(false)}
        onConfirm={() => {
          setSweepOpen(false);
          void executeScan({ all: true });
        }}
        title="Sweep every workspace?"
        description="No workspace is selected. This queues a probe for EVERY due workspace in the fleet — not just this project's sandboxes."
        confirmLabel="Sweep all"
        cancelLabel="Cancel"
        variant="neutral"
      />

      {/* Keyboard hints — a cheap affordance for a keyboard-first workflow. */}
      <p className="text-xs text-slate-400 dark:text-slate-500" data-testid="ws-keyboard-hint">
        j/k navigate, Enter select, Esc close
      </p>
    </div>
  );
};

// ---------------------------------------------------------------------------
// Event detail panel (DriftInboxPage grammar, T6 modifications)
// ---------------------------------------------------------------------------

/** Pre-filled Exception note — names the lever the exception silences so the
 *  operator edits a real sentence instead of typing `ignore_changes` blind. */
const EXCEPTION_NOTE_SUGGESTION =
  'Intentional change — recorded as an exception. Mark the resource with ignore_changes so the detector stops flagging it.';

interface DecideSectionProps {
  event: DriftEvent;
  /** Panel busy key — each direction disables the others while one runs. */
  busy: string;
  /** resolved/accepted: every direction is closed (backend 409s after closure). */
  settled: boolean;
  canEdit: boolean;
  proposalDrafted: boolean;
  /** Revert to code — commissions the guarded AI fix (existing propose flow). */
  onPropose: () => void;
  /** Accept into code — closes the event as `accepted`. */
  onAccept: (note: string) => void;
  /** Exception — closes the event as `resolved` with the note. */
  onResolveException: (note: string) => void;
}

/**
 * T9 — the reconciliation-direction chooser (§2.3 of the master plan). Every
 * option states its CONSEQUENCE before the operator commits; the two closure
 * directions carry their own auditor note (optional / pre-filled), mirroring
 * the resolve-note UX. Acknowledge/Snooze are NOT here — they live in the
 * demoted "More triage" menu rendered beside this section.
 */
const DecideSection: React.FC<DecideSectionProps> = ({
  event,
  busy,
  settled,
  canEdit,
  proposalDrafted,
  onPropose,
  onAccept,
  onResolveException,
}) => {
  const [acceptNote, setAcceptNote] = useState<string>('');
  const [exceptionNote, setExceptionNote] = useState<string>(EXCEPTION_NOTE_SUGGESTION);

  return (
    <div className="space-y-4" data-testid="ws-decide-section">
      <h3 className="text-sm font-semibold text-slate-700 dark:text-slate-300">Decide</h3>

      {/* 1 — Revert to code: commission the guarded AI fix. */}
      <div className="space-y-2 rounded-lg border border-slate-200 dark:border-slate-700 p-3">
        <p className="text-xs font-semibold text-slate-700 dark:text-slate-300">Revert to code</p>
        <p className="text-xs text-slate-500 dark:text-slate-400">
          Commission an AI-drafted fix that reverts the fleet to the code definition.
        </p>
        <Button
          variant="primary"
          size="sm"
          data-testid="ws-propose-fix"
          isLoading={busy === 'propose'}
          disabled={settled || !event.project_id || !canEdit || proposalDrafted || busy !== ''}
          title={
            !event.project_id
              ? 'This event has no project binding, so a proposal cannot be targeted.'
              : !canEdit
                ? 'You need project edit access to commission a proposal.'
                : undefined
          }
          onClick={onPropose}
        >
          {proposalDrafted ? 'Drafted ✓' : 'Revert to code'}
        </Button>
        {!event.project_id && (
          <p className="text-xs text-slate-500 dark:text-slate-400" data-testid="ws-propose-blocked">
            Event lacks a project binding — nothing to target a proposal at.
          </p>
        )}
      </div>

      {/* 2 — Accept into code: the drift is intentional; close as accepted. */}
      <div className="space-y-2 rounded-lg border border-slate-200 dark:border-slate-700 p-3">
        <p className="text-xs font-semibold text-slate-700 dark:text-slate-300">Accept into code</p>
        <p className="text-xs text-slate-500 dark:text-slate-400">
          The drift is intentional — accept it into code and close the finding as accepted.
        </p>
        <div>
          <label
            htmlFor="ws-accept-note"
            className="block text-xs font-medium text-slate-600 dark:text-slate-400 mb-1"
          >
            Acceptance note (optional)
          </label>
          <textarea
            id="ws-accept-note"
            data-testid="ws-accept-note"
            maxLength={2000}
            rows={2}
            value={acceptNote}
            onChange={(mouseEvent) => setAcceptNote(mouseEvent.target.value)}
            placeholder="Why this is intentional (optional)"
            className="w-full bg-white border border-slate-300 rounded-md py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
          />
        </div>
        <Button
          variant="secondary"
          size="sm"
          data-testid="ws-accept-button"
          isLoading={busy === 'accept'}
          disabled={settled || busy !== ''}
          onClick={() => onAccept(acceptNote)}
        >
          Accept into code
        </Button>
      </div>

      {/* 3 — Exception: keep the running state; resolve with the note. */}
      <div className="space-y-2 rounded-lg border border-slate-200 dark:border-slate-700 p-3">
        <p className="text-xs font-semibold text-slate-700 dark:text-slate-300">Exception</p>
        <p className="text-xs text-slate-500 dark:text-slate-400">
          Keep the running state and record an exception for the auditor.
        </p>
        <div>
          <label
            htmlFor="ws-exception-note"
            className="block text-xs font-medium text-slate-600 dark:text-slate-400 mb-1"
          >
            Exception note
          </label>
          <textarea
            id="ws-exception-note"
            data-testid="ws-exception-note"
            maxLength={2000}
            rows={2}
            value={exceptionNote}
            onChange={(mouseEvent) => setExceptionNote(mouseEvent.target.value)}
            className="w-full bg-white border border-slate-300 rounded-md py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
          />
        </div>
        <Button
          variant="danger"
          size="sm"
          data-testid="ws-exception-button"
          isLoading={busy === 'exception'}
          disabled={settled || busy !== ''}
          onClick={() => onResolveException(exceptionNote)}
        >
          Record exception
        </Button>
      </div>
    </div>
  );
};


interface WorkspaceEventDetailPanelProps {
  event: DriftEvent;
  /** 'overlay' = slide-over below xl; 'inline' = master-detail right column. */
  variant?: 'overlay' | 'inline';
  onClose: () => void;
  onAck: (event: DriftEvent) => Promise<boolean>;
  onSnooze: (event: DriftEvent, hours: number) => Promise<boolean>;
  onResolve: (event: DriftEvent, note: string) => Promise<boolean>;
  onAccept: (event: DriftEvent, note: string) => Promise<boolean>;
  /** T7 handoff — fires with the commissioned proposal so the PAGE can select
   *  it in place via ?proposal=<id> (the pane morphs to the review card). */
  onProposalCommissioned?: (proposal: RemediationProposal) => void;
  /** T14 — audit trail of the attached proposal (when loaded); merged with
   *  the event-column milestones at the bottom of the pane. */
  attachedTimeline?: ProposalTimelineItem[] | null;
  /** Honest error line when the attached trail could not be fetched. */
  attachedTimelineError?: string | null;
}

const WorkspaceEventDetailPanel: React.FC<WorkspaceEventDetailPanelProps> = ({
  event,
  variant = 'overlay',
  onClose,
  onAck,
  onSnooze,
  onResolve,
  onAccept,
  onProposalCommissioned,
  attachedTimeline,
  attachedTimelineError,
}) => {
  const hasProjectEditAccess = useAppStore((state) => state.hasProjectEditAccess);
  const [busy, setBusy] = useState<string>('');
  const [snoozeHours, setSnoozeHours] = useState<number>(24);
  const [moreTriageOpen, setMoreTriageOpen] = useState(false);
  const [selectedAttribute, setSelectedAttribute] = useState<string>('');
  const [proposalDrafted, setProposalDrafted] = useState(false);

  const diffs: DriftAttributeDiff[] = Array.isArray(event.attribute_diff) ? event.attribute_diff : [];
  const isAggregate = !event.resource_address || diffs.length === 0;
  const isDark =
    typeof document !== 'undefined' && document.documentElement.classList.contains('dark');

  const active = diffs.find((diff) => diff.attribute === selectedAttribute) ?? diffs[0] ?? null;

  const canEdit = event.project_id ? hasProjectEditAccess(event.project_id) : false;
  // Closure states: the backend 409s every further triage verb once an event is
  // resolved or accepted — the Decide section AND the demoted menu close with it.
  const settled =
    event.effective_status === 'resolved' || event.effective_status === 'accepted';

  const run = async (key: string, action: () => Promise<boolean>) => {
    setBusy(key);
    try {
      await action();
    } finally {
      setBusy('');
    }
  };

  const handleSnoozeSubmit = () => {
    if (snoozeHours < MIN_SNOOZE_HOURS || snoozeHours > MAX_SNOOZE_HOURS) {
      toast.error(`Snooze must be between ${MIN_SNOOZE_HOURS} and ${MAX_SNOOZE_HOURS} hours.`);
      return;
    }
    void run('snooze', () => onSnooze(event, snoozeHours));
  };

  // T7: commission the draft and MORPH IN PLACE — the page selects the new
  // proposal via ?proposal=<id> so this pane becomes the review card. NEVER
  // navigate to another page.
  const handlePropose = async () => {
    if (!event.project_id) return;
    setBusy('propose');
    try {
      // T5 made this resolve to the commissioned proposal (201 {"item":…}).
      const proposal = await proposeRemediationForDrift({
        project_id: event.project_id,
        drift_event_id: event.id,
        trigger: `drift:${event.resource_address ?? 'aggregate'}`,
      });
      setProposalDrafted(true);
      onProposalCommissioned?.(proposal);
      toast.success('Remediation proposal commissioned — reviewing it here.');
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not draft a remediation proposal.');
    } finally {
      setBusy('');
    }
  };

  // ONE body of content, TWO shapes: the same header/meta/diff/triage markup
  // rides in a fixed slide-over (below xl) or an inline pane (the xl+ column).
  const inner = (
    <div
      className={
        variant === 'inline'
          ? 'bg-white dark:bg-slate-900 overflow-y-auto xl:max-h-[calc(100vh-10rem)]'
          : 'fixed inset-y-0 right-0 w-full max-w-3xl bg-white dark:bg-slate-900 z-50 shadow-2xl overflow-y-auto'
      }
      data-testid={variant === 'inline' ? 'ws-detail-inline-panel' : 'ws-detail-panel'}
      onClick={variant === 'inline' ? undefined : (mouseEvent) => mouseEvent.stopPropagation()}
    >
      <div className="flex items-start justify-between p-4 border-b border-slate-200 dark:border-slate-700 sticky top-0 bg-white dark:bg-slate-900">
        <div>
          <h2
            className="text-lg font-bold text-slate-900 dark:text-slate-50 font-mono break-all"
            data-testid="ws-detail-title"
          >
            {event.resource_address ?? 'aggregate event'}
          </h2>
          <div className="flex items-center gap-2 mt-1">
            <Badge variant={severityBadgeVariant(event.severity)}>{event.severity}</Badge>
            <span
              className="px-2 py-0.5 rounded-full text-xs font-semibold capitalize bg-slate-100 text-slate-700 border border-slate-200 dark:bg-slate-700 dark:text-slate-200 dark:border-slate-600"
              data-testid="ws-detail-effective-status"
            >
              {event.effective_status}
            </span>
          </div>
        </div>
        <button
          type="button"
          onClick={onClose}
          data-testid="ws-detail-close"
          aria-label="Close drift event detail"
          className="p-2 rounded-full text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 focus:outline-none focus:ring-2 focus:ring-brand-primary"
        >
          <X className="h-5 w-5" />
        </button>
      </div>

      <div className="p-6 space-y-6">
        {/* Meta grid */}
        <dl className="grid grid-cols-2 gap-3 text-sm" data-testid="ws-detail-meta">
          {[
            ['Workspace', event.workspace_id],
            ['Project', event.project_id ?? '—'],
            ['Scan', event.scan_id ?? '—'],
            ['Action', event.action ?? '—'],
            ['Source', event.source],
            ['Detected', localizeMoment(event.detected_at)],
          ].map(([label, value]) => (
            <div key={String(label)}>
              <dt className="text-xs uppercase tracking-wider text-slate-500 dark:text-slate-400">
                {label}
              </dt>
              <dd className="text-slate-900 dark:text-slate-100 break-all">{value}</dd>
            </div>
          ))}
        </dl>

        {event.advisory_only && (
          <p
            className="text-xs rounded-lg border border-amber-200 bg-amber-50 text-amber-800 px-3 py-2"
            data-testid="ws-detail-advisory-banner"
          >
            SIMULATED: this tool announced what it WOULD change rather than measuring a real system.
          </p>
        )}

        {/* Aggregate notice */}
        {isAggregate && (
          <p
            className="text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 text-slate-600 dark:text-slate-300 px-3 py-2"
            data-testid="ws-detail-aggregate-banner"
          >
            Aggregate event — no per-resource diff available. Re-run a scan to attribute it.
          </p>
        )}

        {/* Attribute diff table + Monaco preview (REUSED component) */}
        {!isAggregate && (
          <div className="space-y-3" data-testid="ws-detail-diff-table">
            <h3 className="text-sm font-semibold text-slate-700 dark:text-slate-300">
              Attribute differences
            </h3>
            <table className="w-full text-xs">
              <thead>
                <tr className="text-left text-slate-500 dark:text-slate-400">
                  <th className="py-1 pr-2 font-semibold">Attribute</th>
                  <th className="py-1 pr-2 font-semibold">Before</th>
                  <th className="py-1 font-semibold">After</th>
                </tr>
              </thead>
              <tbody>
                {diffs.map((diff) => (
                  <tr
                    key={diff.attribute}
                    data-testid={`ws-diff-row-${diff.attribute}`}
                    className={`border-t border-slate-200 dark:border-slate-700 cursor-pointer ${
                      active?.attribute === diff.attribute ? 'bg-brand-primary/5' : ''
                    }`}
                    onClick={() => setSelectedAttribute(diff.attribute)}
                  >
                    <td className="py-1 pr-2 font-mono text-slate-800 dark:text-slate-200">
                      {diff.attribute}
                    </td>
                    <td className="py-1 pr-2 font-mono text-red-600 dark:text-red-400 break-all">
                      {JSON.stringify(diff.before)}
                    </td>
                    <td className="py-1 font-mono text-emerald-600 dark:text-emerald-400 break-all">
                      {JSON.stringify(diff.after)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>

            {active && (
              <React.Suspense fallback={<div className="h-[280px] flex items-center justify-center text-sm text-slate-500">Loading diff…</div>}>
                <MonacoDiffPreview
                  height="280px"
                  language="json"
                  theme={isDark ? 'iacgenieHclDark' : 'iacgenieHclLight'}
                  original={JSON.stringify(active.before, null, 2)}
                  modified={JSON.stringify(active.after, null, 2)}
                />
              </React.Suspense>
            )}
          </div>
        )}

        {/* T9 — Decide: the reconciliation-direction chooser (§2.3). */}
        <DecideSection
          event={event}
          busy={busy}
          settled={settled}
          canEdit={canEdit}
          proposalDrafted={proposalDrafted}
          onPropose={() => void handlePropose()}
          onAccept={(note) => void run('accept', () => onAccept(event, note))}
          onResolveException={(note) => void run('exception', () => onResolve(event, note))}
        />

        {/* Demoted triage: Acknowledge/Snooze keep their handlers behind a menu. */}
        <div className="space-y-2" data-testid="ws-more-triage-wrap">
          <button
            type="button"
            data-testid="ws-more-triage"
            aria-expanded={moreTriageOpen}
            onClick={() => setMoreTriageOpen((open) => !open)}
            className="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200"
          >
            More triage
            <ChevronDown
              className={`h-3.5 w-3.5 transition-transform ${moreTriageOpen ? 'rotate-180' : ''}`}
            />
          </button>
          {moreTriageOpen && (
            <div
              className="space-y-3 rounded-lg border border-slate-200 dark:border-slate-700 p-3"
              data-testid="ws-more-triage-menu"
            >
              <div className="flex flex-wrap gap-2">
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="ws-ack-button"
                  disabled={settled || busy !== '' || event.effective_status === 'acknowledged'}
                  onClick={() => void run('ack', () => onAck(event))}
                >
                  Acknowledge
                </Button>
                {SNOOZE_PRESETS.map((preset) => (
                  <Button
                    key={preset}
                    variant="ghost"
                    size="sm"
                    data-testid={`ws-snooze-${preset}`}
                    disabled={settled || busy !== ''}
                    onClick={() => {
                      setSnoozeHours(preset);
                      void run(`snooze-${preset}`, () => onSnooze(event, preset));
                    }}
                  >
                    Snooze {preset}h
                  </Button>
                ))}
              </div>
              <div className="flex flex-wrap items-end gap-3">
                <div>
                  <label
                    htmlFor="ws-snooze-hours"
                    className="block text-xs font-medium text-slate-600 dark:text-slate-400 mb-1"
                  >
                    Custom snooze (hours)
                  </label>
                  <input
                    id="ws-snooze-hours"
                    data-testid="ws-snooze-hours"
                    type="number"
                    min={MIN_SNOOZE_HOURS}
                    max={MAX_SNOOZE_HOURS}
                    step="0.25"
                    value={snoozeHours}
                    onChange={(mouseEvent) => setSnoozeHours(Number(mouseEvent.target.value))}
                    className="w-32 bg-white border border-slate-300 rounded-md py-1.5 px-2 text-sm dark:bg-slate-800 dark:border-slate-600"
                  />
                </div>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="ws-snooze-custom"
                  disabled={settled || busy !== ''}
                  onClick={handleSnoozeSubmit}
                >
                  Snooze
                </Button>
              </div>
            </div>
          )}
        </div>
        {/* T14 — lifecycle timeline: event-column milestones merged with the
            attached proposal's audit trail, grouped by day. */}
        <div data-testid="ws-event-timeline">
          <LifecycleTimeline
            entries={mergeEventTimeline(event, attachedTimeline)}
            error={attachedTimelineError ?? null}
            title="Lifecycle"
          />
        </div>
      </div>
    </div>
  );

  if (variant === 'inline') {
    return (
      <div
        className="rounded-xl border border-slate-200 dark:border-slate-700 shadow-sm"
        data-testid="ws-detail-inline"
      >
        {inner}
      </div>
    );
  }

  return (
    <div
      className="fixed inset-0 bg-black/60 z-40 transition-opacity"
      data-testid="ws-detail-overlay"
      onClick={onClose}
    >
      {inner}
    </div>
  );
};

export default DriftWorkspacePage;
