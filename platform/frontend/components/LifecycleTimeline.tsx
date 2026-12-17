// SPDX-License-Identifier: MPL-2.0
/**
 * T14 — per-item lifecycle timeline for the drift workspace.
 *
 * Day-grouped, human-vs-agent badged trail rendered at the bottom of BOTH
 * detail panes. Visual cousins of ui/StateTimeline.tsx (round icon chip +
 * vertical rail) but deliberately NOT importing it: StateTimeline is
 * session-state-specific (SessionState union) and the master plan forbids
 * reusing it here.
 *
 * HONESTY RULES: an empty trail says "No recorded events yet" (never a
 * fabricated success); an unknown audit action renders its RAW action string
 * (no invented label); a missing actor is simply omitted (never guessed).
 */
import React from 'react';
import { AlertCircle, CheckCircle2, Clock, RotateCcw, XCircle } from 'lucide-react';

import Badge from '../ui/Badge';
import type { DriftEvent } from '../services/driftService';
import type { ProposalTimelineItem } from '../services/remediationService';

export type TimelineActorKind = 'human' | 'agent';

export interface LifecycleTimelineEntry {
  /** Stable key: audit row id, or `${event.id}:${column}` for milestones. */
  id: string;
  /** ISO timestamp — the sort + day-group key. */
  timestamp: string;
  /** Short human label ("Approved", "Detected", …). */
  label: string;
  /** Optional second line (resolution note, denial code, audit detail). */
  detail?: string | null;
  /** Actor display name (user id or agent name); null when unattributed. */
  actor?: string | null;
  actorKind: TimelineActorKind;
}

interface LifecycleTimelineProps {
  entries: LifecycleTimelineEntry[];
  /** Heading above the list (e.g. "Lifecycle"). */
  title?: string;
  /** While true, render a loading line instead of the list. */
  loading?: boolean;
  /** Non-null renders an honest error line instead of the list. */
  error?: string | null;
}

/**
 * Audit actions written by NON-HUMAN actors. Checked FIRST: the apply
 * executor stamps `approved_by` (a human uid) onto applied/apply_failed/
 * rolled_back rows (apply_executor.py:393,491,540,723), so attribution
 * alone would mis-badge machine work as human.
 */
const AGENT_ACTIONS = new Set([
  'remediation.proposal.applied',
  'remediation.proposal.apply_failed',
  'remediation.proposal.rolled_back',
  'remediation.proposal.auto_approved',
  'remediation.proposal.classified',
]);

/** System actor ids stamped by workers/engines instead of a real user. */
const SYSTEM_ACTORS = new Set(['remediation_apply', 'remediation-agent']);

const ACTION_LABELS: Record<string, string> = {
  'remediation.proposal.approved': 'Approved',
  'remediation.proposal.rejected': 'Rejected',
  'remediation.proposal.applied': 'Applied',
  'remediation.proposal.apply_failed': 'Apply failed',
  'remediation.proposal.rolled_back': 'Rolled back',
  'remediation.proposal.auto_approved': 'Auto-approved',
  'remediation.proposal.classified': 'Classified',
  'remediation.decision.denied': 'Decision denied',
  'remediation.escalation.raised': 'Escalated',
  'remediation.escalation.resolved': 'Escalation resolved',
};

const labelForAction = (action: string): string => ACTION_LABELS[action] ?? action;

const actorKindFor = (action: string, actor: string | null | undefined): TimelineActorKind => {
  if (AGENT_ACTIONS.has(action)) return 'agent';
  if (!actor) return 'agent';
  if (SYSTEM_ACTORS.has(actor) || actor.includes('agent') || actor.includes('system')) {
    return 'agent';
  }
  return 'human';
};

/** Compact, honest rendering of an audit `details` payload (JSON or null). */
export const formatAuditDetail = (details: unknown): string | null => {
  if (details == null || details === '') return null;
  if (typeof details === 'string') return details;
  if (typeof details === 'object' && !Array.isArray(details)) {
    const record = details as Record<string, unknown>;
    const parts: string[] = [];
    for (const key of ['code', 'message', 'reason', 'comment']) {
      const value = record[key];
      if (typeof value === 'string' && value.trim()) parts.push(`${key}: ${value}`);
    }
    return parts.length ? parts.join(' — ') : null;
  }
  return null;
};

const formatMoment = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  return moment.toLocaleString();
};

/** Server audit rows → timeline entries (oldest first). */
export const auditItemsToEntries = (items: ProposalTimelineItem[]): LifecycleTimelineEntry[] =>
  items
    .filter((item) => Boolean(item?.created_at))
    .map((item) => ({
      id: String(item.id),
      timestamp: String(item.created_at),
      label: labelForAction(String(item.action ?? '')),
      detail: formatAuditDetail(item.details),
      actor: item.actor_user_id ? String(item.actor_user_id) : null,
      actorKind: actorKindFor(String(item.action ?? ''), item.actor_user_id),
    }))
    .sort((left, right) => left.timestamp.localeCompare(right.timestamp));

/**
 * Event-column milestones (kanban T14 NOTE): triage verbs write NO audit rows
 * (routers/drift.py::_transition), so the event side of the trail rests on the
 * ledger columns. Detection/recording are scanner facts (agent badge);
 * ack/snooze/resolve are human triage. Snooze has NO actor column
 * (drift_events lacks snoozed_by) — rendered without an actor, never guessed.
 */
export const eventMilestoneEntries = (event: DriftEvent): LifecycleTimelineEntry[] => {
  const entries: LifecycleTimelineEntry[] = [];
  if (event.detected_at) {
    entries.push({ id: `${event.id}:detected`, timestamp: event.detected_at, label: 'Detected', actorKind: 'agent', actor: null });
  }
  if (event.created_at) {
    entries.push({ id: `${event.id}:created`, timestamp: event.created_at, label: 'Recorded', actorKind: 'agent', actor: null });
  }
  if (event.acknowledged_at) {
    entries.push({
      id: `${event.id}:acknowledged`, timestamp: event.acknowledged_at, label: 'Acknowledged',
      actor: event.acknowledged_by ?? null, actorKind: 'human',
    });
  }
  if (event.snoozed_until) {
    entries.push({
      id: `${event.id}:snoozed`, timestamp: event.snoozed_until, label: 'Snoozed',
      detail: `Until ${formatMoment(event.snoozed_until)}`, actorKind: 'human', actor: null,
    });
  }
  if (event.resolved_at) {
    entries.push({
      id: `${event.id}:resolved`, timestamp: event.resolved_at, label: 'Resolved',
      detail: event.resolution_note ?? null, actor: event.resolved_by ?? null, actorKind: 'human',
    });
  }
  return entries.sort((left, right) => left.timestamp.localeCompare(right.timestamp));
};

/** Event milestones + attached-proposal audit trail, interleaved oldest first. */
export const mergeEventTimeline = (
  event: DriftEvent,
  auditItems: ProposalTimelineItem[] | null | undefined,
): LifecycleTimelineEntry[] =>
  [...eventMilestoneEntries(event), ...auditItemsToEntries(auditItems ?? [])].sort((left, right) =>
    left.timestamp.localeCompare(right.timestamp),
  );

const DAY_LABEL_OPTIONS: Intl.DateTimeFormatOptions = {
  year: 'numeric', month: 'short', day: 'numeric',
};

/** UTC calendar day — deterministic across timezones (fixtures are +00:00). */
const dayKeyOf = (timestamp: string): string => {
  const moment = new Date(timestamp);
  return Number.isNaN(moment.getTime()) ? timestamp : moment.toISOString().slice(0, 10);
};

const dayLabelOf = (key: string): string => {
  const moment = new Date(`${key}T00:00:00Z`);
  return Number.isNaN(moment.getTime()) ? key : moment.toLocaleDateString('en-US', DAY_LABEL_OPTIONS);
};

const entryTimeOf = (timestamp: string): string => {
  const moment = new Date(timestamp);
  return Number.isNaN(moment.getTime()) ? timestamp : moment.toLocaleTimeString();
};

/** Icon + colour per entry — the StateTimeline visual vocabulary, remapped. */
const iconFor = (entry: LifecycleTimelineEntry): React.ReactNode => {
  const className = 'w-4 h-4';
  switch (entry.label) {
    case 'Approved':
    case 'Applied':
    case 'Resolved':
    case 'Auto-approved':
    case 'Escalation resolved':
      return <CheckCircle2 className={`${className} text-green-600`} />;
    case 'Rejected':
    case 'Apply failed':
      return <XCircle className={`${className} text-red-600`} />;
    case 'Decision denied':
    case 'Escalated':
      return <AlertCircle className={`${className} text-amber-600`} />;
    case 'Rolled back':
      return <RotateCcw className={`${className} text-amber-600`} />;
    default:
      return <Clock className={`${className} text-gray-600`} />;
  }
};

const LifecycleTimeline: React.FC<LifecycleTimelineProps> = ({
  entries,
  title,
  loading = false,
  error = null,
}) => {
  const days = React.useMemo(() => {
    const sorted = [...entries].sort((left, right) => left.timestamp.localeCompare(right.timestamp));
    const groups: { key: string; label: string; entries: LifecycleTimelineEntry[] }[] = [];
    for (const entry of sorted) {
      const key = dayKeyOf(entry.timestamp);
      const last = groups[groups.length - 1];
      if (last && last.key === key) last.entries.push(entry);
      else groups.push({ key, label: dayLabelOf(key), entries: [entry] });
    }
    return groups;
  }, [entries]);

  if (loading) {
    return (
      <p className="py-4 text-sm text-slate-500 dark:text-slate-400" data-testid="timeline-loading">
        Loading timeline…
      </p>
    );
  }
  if (error) {
    return (
      <p className="py-4 text-sm text-red-600 dark:text-red-400" data-testid="timeline-error">
        Timeline unavailable: {error}
      </p>
    );
  }
  if (entries.length === 0) {
    return (
      <p className="py-4 text-sm text-slate-500 dark:text-slate-400" data-testid="timeline-empty">
        No recorded events yet
      </p>
    );
  }

  return (
    <div className="space-y-4" data-testid="lifecycle-timeline">
      {title && (
        <h3 className="text-sm font-semibold text-slate-700 dark:text-slate-300">{title}</h3>
      )}
      {days.map((day) => (
        <div key={day.key} data-testid="timeline-day">
          <h4
            className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400 mb-2"
            data-testid="timeline-day-header"
          >
            {day.label}
          </h4>
          <div className="space-y-3">
            {day.entries.map((entry, index) => (
              <div key={entry.id} className="relative flex items-start gap-3" data-testid="timeline-entry">
                {index < day.entries.length - 1 && (
                  <div className="absolute left-4 top-8 bottom-[-12px] w-0.5 bg-slate-200 dark:bg-slate-700" />
                )}
                <div className="flex-shrink-0 w-8 h-8 rounded-full flex items-center justify-center bg-slate-100 dark:bg-slate-800">
                  {iconFor(entry)}
                </div>
                <div className="flex-1 min-w-0">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                      {entry.label}
                    </span>
                    <span className="text-xs text-slate-500 dark:text-slate-400 font-mono whitespace-nowrap">
                      {entryTimeOf(entry.timestamp)}
                    </span>
                  </div>
                  <div className="flex items-center gap-2 mt-0.5">
                    <Badge variant={entry.actorKind === 'agent' ? 'info' : 'neutral'}>
                      {entry.actorKind === 'agent' ? 'Agent' : 'Human'}
                    </Badge>
                    {entry.actor && (
                      <span className="text-xs text-slate-500 dark:text-slate-400 break-all">
                        {entry.actor}
                      </span>
                    )}
                  </div>
                  {entry.detail && (
                    <p className="text-xs text-slate-600 dark:text-slate-400 mt-0.5 break-words">
                      {entry.detail}
                    </p>
                  )}
                </div>
              </div>
            ))}
          </div>
        </div>
      ))}
    </div>
  );
};

export default LifecycleTimeline;
