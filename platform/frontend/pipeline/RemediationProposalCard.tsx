// SPDX-License-Identifier: MPL-2.0
/**
 * RemediationProposalCard — the human decision surface of the Guarded Remediation
 * Loop (EVOLUTION-PLAN §F7, action item F7.11).
 *
 * One card answers, in this order: WHAT is proposed (title/summary/diff), WHETHER
 * it may be acted on now (change window), WHETHER the machines agreed (gate
 * checklist), WHAT ELSE it touches (blast radius + resource impact), HOW it can be
 * undone (rollback artifact) and finally WHO may decide (role-gated Approve /
 * Reject / Rollback).
 *
 * PRESENTATIONAL BY DESIGN: this component performs no fetching. The parent owns
 * the service call (services/remediationService) and feeds `proposal`, `error` and
 * `busy` down — which is also why the three states below are visually DISTINCT:
 *   • error      → a red panel carrying the server's own words, nothing else;
 *   • proposal === null → an aria-busy skeleton (never a fabricated proposal);
 *   • otherwise  → the real card, with per-section "nothing recorded" lines
 *     wherever the server omitted data instead of quietly drawing zeros.
 *
 * APPROVAL SAFETY mirrors the plan: only owner/admin may decide, a single failed
 * gate blocks approval outright, and acting outside a configured change window
 * requires an explicit emergency approver. Disabled controls always carry the
 * reason underneath them — a greyed-out button with no explanation is a bug report
 * waiting to happen.
 */
import React, { useMemo, useState } from 'react';
import { AlertTriangle, Check, FileDiff, Loader2, RotateCcw, X } from 'lucide-react';

import { DiffPanel } from './DiffPanel';
import GateChecklist, { gateLabel } from './GateChecklist';
import RepairDiffModal from './RepairDiffModal';
import { evaluateChangeWindow } from './changeWindow';
import { PERMISSION_HINTS } from '../constants/roles';
import PermissionDenied from '../components/ui/PermissionDenied';
import ConfirmDialog from '../ui/ConfirmDialog';
import { useAbilities } from '../hooks/useAbilities';
import type { Role } from '../constants/roles';
import type { ProposalStatus, RemediationProposal } from '../services/remediationService';

export interface RemediationProposalCardProps {
  /** null ⇒ still loading. */
  proposal: RemediationProposal | null;
  /** Truthy ⇒ error state wins over EVERYTHING else. */
  error?: string | null;
  /** Already normalised upstream by constants/roles.normalizeRole. */
  currentUserRole?: Role | null;
  /** Holds an emergency role ⇒ may approve outside the change window. */
  isEmergencyApprover?: boolean;
  /** Injected clock for the change-window check (frozen in tests). */
  now?: Date;
  busy?: 'approve' | 'reject' | 'rollback' | null;
  onApprove: () => void;
  onReject: (reason?: string) => void;
  onRollback: () => void;
  /** When provided, the provenance strip's `drift <id>` fact renders as a
   *  clickable link asking the parent to select the originating drift event.
   *  Absent ⇒ the fact stays inert text (rendering unchanged). */
  onDriftEventClick?: (driftEventId: string) => void;
}

const dash = (value: number | string | null | undefined): string =>
  value === null || value === undefined || value === '' ? '—' : String(value);

/** 'rolled_back' → 'Rolled back'. Cosmetic only; the wire value never changes. */
const statusLabel = (status: string): string => {
  const spaced = status.replace('_', ' ');
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
};

const NEUTRAL_PILL =
  'bg-slate-100 text-slate-700 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700';

const STATUS_PILLS: Record<ProposalStatus, string> = {
  drafted: NEUTRAL_PILL,
  gated:
    'bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-900',
  approved:
    'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-900',
  applied:
    'bg-violet-50 text-violet-700 border-violet-200 dark:bg-violet-950/40 dark:text-violet-300 dark:border-violet-900',
  rejected:
    'bg-red-50 text-red-700 border-red-200 dark:bg-red-950/40 dark:text-red-300 dark:border-red-900',
  rolled_back:
    'bg-orange-50 text-orange-700 border-orange-200 dark:bg-orange-950/40 dark:text-orange-300 dark:border-orange-900',
  expired:
    'bg-gray-100 text-gray-700 border-gray-200 dark:bg-gray-800 dark:text-gray-300 dark:border-gray-700',
};

const AMBER_BANNER =
  'rounded-md border border-amber-200 dark:border-amber-900 bg-amber-50 dark:bg-amber-950/30 px-3 py-2 text-xs text-amber-800 dark:text-amber-200';

const MUTED_LINE = 'px-4 pb-3 text-xs text-slate-500 dark:text-slate-400';

const SECTION_TITLE =
  'text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400';

const formatMonthlyCost = (amount: number): string =>
  `${amount >= 0 ? '+' : '-'}$${Math.abs(amount).toFixed(2)}/mo`;

interface StatTileProps {
  label: string;
  value: string;
  danger?: boolean;
}

const StatTile: React.FC<StatTileProps> = ({ label, value, danger = false }) => (
  <div
    className={`rounded-md border px-2.5 py-2 ${
      danger
        ? 'border-red-200 bg-red-50 dark:border-red-900 dark:bg-red-950/30'
        : 'border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/50'
    }`}
  >
    <dt className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
      {label}
    </dt>
    <dd
      className={`mt-0.5 text-sm font-semibold ${
        danger ? 'text-red-700 dark:text-red-300' : 'text-slate-800 dark:text-slate-200'
      }`}
    >
      {value}
    </dd>
  </div>
);

const RemediationProposalCard: React.FC<RemediationProposalCardProps> = (props) => {
  const { proposal, error = null } = props;

  // ---- STATE 1: the server refused to answer. Say so, and stop talking. -------
  if (error) {
    return (
      <div
        role="alert"
        className="rounded-lg border border-red-200 dark:border-red-900 bg-red-50 dark:bg-red-950/30 px-4 py-3"
      >
        <p className="text-sm font-semibold text-red-700 dark:text-red-300">
          Could not load proposal.
        </p>
        <p className="mt-1 break-all font-mono text-xs text-red-700 dark:text-red-300">
          {error}
        </p>
      </div>
    );
  }

  // ---- STATE 2: nothing arrived yet. Never invent a proposal to fill the hole. -
  if (!proposal) {
    return (
      <div
        aria-busy="true"
        className="rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-4 py-3"
      >
        <p className="text-xs text-slate-500 dark:text-slate-400 animate-pulse">
          Loading proposal…
        </p>
        <div aria-hidden="true" className="mt-3 space-y-2 animate-pulse">
          <div className="h-4 w-2/3 rounded bg-slate-200 dark:bg-slate-800" />
          <div className="h-3 w-1/3 rounded bg-slate-200 dark:bg-slate-800" />
          <div className="h-3 w-full rounded bg-slate-200 dark:bg-slate-800" />
          <div className="h-3 w-5/6 rounded bg-slate-200 dark:bg-slate-800" />
          <div className="h-16 w-full rounded bg-slate-200 dark:bg-slate-800" />
        </div>
      </div>
    );
  }

  // Narrowed above: a proposal that survived the null check is handed on intact.
  return <LoadedCard {...props} proposal={proposal} />;
};

/** Split out so the derived, gate/window arithmetic below never fights the hooks. */
const LoadedCard: React.FC<RemediationProposalCardProps & { proposal: RemediationProposal }> = ({
  proposal,
  currentUserRole = null,
  isEmergencyApprover = false,
  now,
  busy = null,
  onApprove,
  onReject,
  onRollback,
  onDriftEventClick,
}) => {
  const [diffOpen, setDiffOpen] = useState(false);
  const [rejectOpen, setRejectOpen] = useState(false);
  const [rejectReason, setRejectReason] = useState('');
  const [confirmApproveOpen, setConfirmApproveOpen] = useState(false);

  const clock = now ?? new Date();

  const gates = useMemo(
    () => (Array.isArray(proposal.gates) ? proposal.gates : []),
    [proposal.gates]
  );
  const diffFiles = useMemo(
    () => (Array.isArray(proposal.diff_files) ? proposal.diff_files : []),
    [proposal.diff_files]
  );
  const impactedResources = useMemo(
    () => (Array.isArray(proposal.impacted_resources) ? proposal.impacted_resources : []),
    [proposal.impacted_resources]
  );

  // Provenance strip: who drafted it, when, and which drift event triggered it.
  // The drift fact carries its id so the render pass can turn it into a link
  // when — and only when — the parent wires onDriftEventClick.
  const metaFacts: Array<{ text: string; driftEventId?: string }> = [
    { text: dash(proposal.id) },
    { text: dash(proposal.created_by_agent) },
    { text: dash(proposal.created_at) },
    ...(proposal.drift_event_id
      ? [{ text: `drift ${proposal.drift_event_id}`, driftEventId: proposal.drift_event_id }]
      : []),
  ];

  // Narrowing happens INSIDE this callback so the click handler never sees a
  // possibly-null event id.
  const openDriftEvent = (): void => {
    if (proposal.drift_event_id && onDriftEventClick) {
      onDriftEventClick(proposal.drift_event_id);
    }
  };

  const failedGates = gates.filter((gate) => gate && gate.verdict === 'fail');
  const evaluation = evaluateChangeWindow(clock, proposal.change_windows);
  const blast = proposal.blast_radius;
  const rollbackPlan = proposal.rollback_plan;

  // F8.4 - the role says MAY, the ability map says MAY-NOW. The role comes from
  // the user profile; the abilities endpoint additionally knows org memberships
  // and per-project overrides, so a demoted admin sees the truth here instead of
  // discovering it through a 403 toast. Local role stays the FIRST gate: when the
  // abilities endpoint is unreachable the card behaves exactly as it did.
  const abilities = useAbilities({ role: currentUserRole });
  const roleAllowsDeciding = currentUserRole === 'owner' || currentUserRole === 'admin';
  const canDecide = roleAllowsDeciding && abilities.can('remediation:approve');
  const mayReject = roleAllowsDeciding && abilities.can('remediation:reject');
  const mayRollback = roleAllowsDeciding && abilities.can('remediation:rollback');
  // Server disagrees with the local role => say so instead of greying out silently.
  const abilityOverridesRole = roleAllowsDeciding && !abilities.can('remediation:approve');
  const decidable = proposal.status === 'drafted' || proposal.status === 'gated';
  const anyBusy = busy !== null;

  const approveAllowed =
    canDecide && failedGates.length === 0 && (evaluation.inWindow || isEmergencyApprover);
  const approveEnabled = approveAllowed && !anyBusy;
  const rejectEnabled = mayReject && !anyBusy;
  const rollbackEnabled = mayRollback && !anyBusy;

  // Highest-priority applicable hint only — stacked excuses read as noise.
  let approveHint: string | null = null;
  let approveHintIsAmber = false;
  if (!canDecide) {
    approveHint = PERMISSION_HINTS.manageTeam;
  } else if (failedGates.length > 0) {
    approveHint = 'Approval blocked by failed gate(s).';
  } else if (!evaluation.inWindow && !isEmergencyApprover) {
    approveHint = evaluation.label;
    approveHintIsAmber = true;
  }

  // ---- T10 APPROVAL SAFETY ---------------------------------------------------
  // A blast radius that destroys resources, moves cost off zero, or spans more
  // than one environment earns an explicit restatement BEFORE the apply fires.
  // Safe proposals keep the single-click path untouched.
  const destroyedCount = blast ? blast.resources_destroyed : 0;
  const costDelta =
    blast && typeof blast.estimated_cost_delta_usd === 'number'
      ? blast.estimated_cost_delta_usd
      : null;
  const envList = blast && Array.isArray(blast.environments) ? blast.environments : [];

  const dangerFacts: string[] = [];
  if (destroyedCount > 0) {
    dangerFacts.push(
      `${destroyedCount} resource${destroyedCount === 1 ? '' : 's'} destroyed`,
    );
  }
  if (costDelta !== null && costDelta !== 0) {
    dangerFacts.push(`estimated cost ${formatMonthlyCost(costDelta)}`);
  }
  if (envList.length > 1) {
    dangerFacts.push(`${envList.length} environments (${envList.join(', ')})`);
  }
  const needsApprovalConfirm = dangerFacts.length > 0;

  // ONE gate for BOTH approve paths (footer button + diff-modal Approve):
  // dangerous ⇒ confirm first; safe ⇒ fire immediately.
  const requestApprove = (): void => {
    if (needsApprovalConfirm) {
      setConfirmApproveOpen(true);
      return;
    }
    onApprove();
  };

  const confirmApprove = (): void => {
    setConfirmApproveOpen(false);
    setDiffOpen(false); // the diff modal (if it opened the confirm) closes too
    onApprove();
  };

  const confirmReject = (): void => {
    const trimmed = rejectReason.trim();
    setRejectOpen(false);
    setRejectReason('');
    onReject(trimmed === '' ? undefined : trimmed);
  };

  return (
    <article className="rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 overflow-hidden">
      {/* (a) Header -------------------------------------------------------- */}
      <header className="px-4 py-3 border-b border-slate-200 dark:border-slate-700">
        <div className="flex items-start justify-between gap-3">
          <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
            {dash(proposal.title)}
          </h3>
          <span
            className={`shrink-0 rounded-full border px-2 py-0.5 text-xs font-semibold uppercase tracking-wide ${
              STATUS_PILLS[proposal.status] ?? NEUTRAL_PILL
            }`}
          >
            {statusLabel(String(proposal.status))}
          </span>
        </div>
        {/* One span per fact so a tester (or a screen reader pause) can isolate it.
            The drift fact upgrades to a button ONLY when onDriftEventClick is wired. */}
        <p className="mt-1 flex flex-wrap items-center gap-x-1.5 text-xs font-mono text-slate-500 dark:text-slate-400">
          {metaFacts.map((fact, index) => {
            const driftLink = fact.driftEventId !== undefined && onDriftEventClick !== undefined;
            return (
              <React.Fragment key={`${fact.text}-${index}`}>
                {index > 0 && (
                  <span aria-hidden="true" className="text-slate-300 dark:text-slate-600">
                    ·
                  </span>
                )}
                {driftLink ? (
                  <button
                    type="button"
                    data-testid="proposal-drift-link"
                    onClick={openDriftEvent}
                    className="underline decoration-dotted underline-offset-2 transition-colors hover:text-slate-700 dark:hover:text-slate-200"
                  >
                    {fact.text}
                  </button>
                ) : (
                  <span>{fact.text}</span>
                )}
              </React.Fragment>
            );
          })}
        </p>
        {proposal.summary ? (
          <p className="mt-2 text-xs text-slate-600 dark:text-slate-400">{proposal.summary}</p>
        ) : null}
      </header>

      {/* (b) Change-window indicator --------------------------------------- */}
      {evaluation.configured &&
        (evaluation.inWindow ? (
          <p className="px-4 pt-3">
            <span className="inline-flex items-center gap-1.5 rounded-md border border-emerald-200 dark:border-emerald-900 bg-emerald-50 dark:bg-emerald-950/30 px-2.5 py-1 text-xs font-medium text-emerald-700 dark:text-emerald-300">
              {evaluation.label}
            </span>
          </p>
        ) : (
          <div className="px-4 pt-3">
            <p className={AMBER_BANNER}>
              <AlertTriangle size={12} className="mr-1.5 inline align-text-bottom" aria-hidden="true" />
              {evaluation.label}
            </p>
          </div>
        ))}
      {proposal.window_ok === false && (
        <div className="px-4 pt-2">
          <p className={AMBER_BANNER}>Server reports this proposal outside its change window.</p>
        </div>
      )}

      {/* (c) Gates --------------------------------------------------------- */}
      <div className="px-4 py-3 space-y-2">
        <GateChecklist gates={gates} />
        {failedGates.length > 0 && (
          <div
            role="alert"
            className="rounded-md border border-red-200 dark:border-red-900 bg-red-50 dark:bg-red-950/30 px-3 py-2"
          >
            <p className="text-xs font-semibold text-red-700 dark:text-red-300">
              Approval blocked — {failedGates.length} gate(s) failed.
            </p>
            <ul className="mt-1 list-disc pl-4 text-xs text-red-700 dark:text-red-300">
              {failedGates.map((gate, index) => (
                <li key={`${gate.gate}-${index}`}>{gateLabel(String(gate.gate))}</li>
              ))}
            </ul>
          </div>
        )}
      </div>

      {/* (d) Blast radius -------------------------------------------------- */}
      {blast ? (
        <div className="px-4 pb-3 space-y-2">
          <h4 className={SECTION_TITLE}>Blast radius</h4>
          <dl className="grid grid-cols-2 md:grid-cols-5 gap-2">
            <StatTile label="Added" value={dash(blast.resources_added)} />
            <StatTile label="Changed" value={dash(blast.resources_changed)} />
            <StatTile
              label="Destroyed"
              value={dash(blast.resources_destroyed)}
              danger={Boolean(blast.resources_destroyed) && blast.resources_destroyed > 0}
            />
            <StatTile
              label="Environments"
              value={
                Array.isArray(blast.environments) && blast.environments.length > 0
                  ? blast.environments.join(', ')
                  : '—'
              }
            />
            <StatTile
              label="Est. cost Δ"
              value={
                typeof blast.estimated_cost_delta_usd === 'number'
                  ? formatMonthlyCost(blast.estimated_cost_delta_usd)
                  : '—'
              }
            />
          </dl>
          {Array.isArray(blast.notes) && blast.notes.length > 0 && (
            <ul className="list-disc pl-4 text-xs text-slate-600 dark:text-slate-400">
              {blast.notes.map((note, index) => (
                <li key={`blast-note-${index}`}>{note}</li>
              ))}
            </ul>
          )}
        </div>
      ) : (
        <p className={MUTED_LINE}>No blast-radius analysis recorded for this proposal.</p>
      )}

      {/* (e) Resource impact ----------------------------------------------- */}
      {impactedResources.length > 0 ? (
        <div className="px-4 pb-3 space-y-2">
          <h4 className={SECTION_TITLE}>Resource impact</h4>
          <DiffPanel
            resources={impactedResources}
            showCostImpact
            className="max-h-64 overflow-y-auto rounded-lg border border-slate-200 dark:border-slate-700"
          />
        </div>
      ) : (
        <p className={MUTED_LINE}>No resource-level impact data recorded.</p>
      )}

      {/* (f) Rollback plan -------------------------------------------------- */}
      {rollbackPlan ? (
        <div className="px-4 pb-3 space-y-2">
          <h4 className={SECTION_TITLE}>Rollback plan</h4>
          {rollbackPlan.available ? (
            <>
              <dl className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                {[
                  { label: 'State version', value: rollbackPlan.state_version },
                  { label: 'Code ref', value: rollbackPlan.code_ref },
                  { label: 'Captured', value: rollbackPlan.created_at },
                ].map((field) => (
                  <div
                    key={field.label}
                    className="rounded-md border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/50 px-2.5 py-2"
                  >
                    <dt className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                      {field.label}
                    </dt>
                    <dd className="mt-0.5 break-all font-mono text-xs text-slate-700 dark:text-slate-300">
                      {dash(field.value)}
                    </dd>
                  </div>
                ))}
              </dl>
              {Array.isArray(rollbackPlan.steps) && rollbackPlan.steps.length > 0 && (
                <ol className="ml-4 list-decimal space-y-0.5 text-xs text-slate-600 dark:text-slate-400">
                  {rollbackPlan.steps.map((step, index) => (
                    <li key={`rollback-step-${index}`}>{step}</li>
                  ))}
                </ol>
              )}
            </>
          ) : (
            <p className={AMBER_BANNER}>
              Rollback artifact not available — apply will not be reversible from this proposal.
            </p>
          )}
        </div>
      ) : (
        <p className={MUTED_LINE}>No rollback artifact recorded.</p>
      )}

      {/* P2c — drafting refusal: surface the server's own wording, loudly. */}
      {typeof proposal.draft_error === 'string' && proposal.draft_error.trim() && (
        <div
          role="alert"
          className="mx-4 mb-3 rounded-md border border-red-200 dark:border-red-900 bg-red-50 dark:bg-red-950/30 px-3 py-2"
        >
          <p className="text-xs font-semibold text-red-700 dark:text-red-300">
            Draft error \u2014 {proposal.draft_error}
          </p>
        </div>
      )}

      {/* (g)+(h) Decision footer -------------------------------------------- */}
      <footer className="px-4 py-3 border-t border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900/60">
        {abilityOverridesRole && (
          <PermissionDenied
            compact
            className="mb-2 w-full"
            action="remediation:approve"
            requiredRole="admin"
            title="This proposal is not yours to decide"
            description="Your project role changed since sign-in - refresh to pick up the new permissions."
          />
        )}
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setDiffOpen(true)}
            className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors mr-auto"
          >
            <FileDiff size={12} />
            View proposed diff
          </button>

          {decidable && (
            <>
              <button
                type="button"
                onClick={requestApprove}
                disabled={!approveEnabled}
                className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-emerald-600 text-white hover:bg-emerald-500 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
              >
                {busy === 'approve' ? (
                  <Loader2 size={12} className="animate-spin" aria-hidden="true" />
                ) : (
                  <Check size={12} />
                )}
                {busy === 'approve' ? 'Approving…' : 'Approve'}
              </button>
              <button
                type="button"
                onClick={() => setRejectOpen((prev) => !prev)}
                disabled={!rejectEnabled}
                className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md border border-red-200 dark:border-red-900 text-red-700 dark:text-red-300 hover:bg-red-50 dark:hover:bg-red-950/30 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
              >
                <X size={12} />
                {busy === 'reject' ? 'Rejecting…' : 'Reject'}
              </button>
            </>
          )}

          {proposal.status === 'applied' && (
            <button
              type="button"
              onClick={onRollback}
              disabled={!rollbackEnabled}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md border border-red-300 dark:border-red-800 text-red-700 dark:text-red-300 hover:bg-red-50 dark:hover:bg-red-950/30 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
            >
              {busy === 'rollback' ? (
                <Loader2 size={12} className="animate-spin" aria-hidden="true" />
              ) : (
                <RotateCcw size={12} />
              )}
              {busy === 'rollback' ? 'Rolling back…' : 'Rollback'}
            </button>
          )}
        </div>

        {approveHint && decidable && (
          <p
            className={`mt-2 text-xs ${
              approveHintIsAmber
                ? 'text-amber-700 dark:text-amber-300'
                : 'text-slate-500 dark:text-slate-400'
            }`}
          >
            {approveHint}
          </p>
        )}

        {proposal.status === 'applied' && !canDecide && (
          <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
            {PERMISSION_HINTS.manageTeam}
          </p>
        )}

        {decidable && rejectOpen && (
          <div className="mt-2 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-2">
            <label
              htmlFor="remediation-reject-reason"
              className="block text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400"
            >
              Reason (optional)
            </label>
            <textarea
              id="remediation-reject-reason"
              rows={2}
              value={rejectReason}
              onChange={(event) => setRejectReason(event.target.value)}
              className="mt-1 w-full rounded-md border border-slate-200 dark:border-slate-700 bg-transparent px-2 py-1.5 text-xs text-slate-700 dark:text-slate-300 focus:outline-none focus:ring-1 focus:ring-red-400"
            />
            <div className="mt-2 flex items-center gap-2">
              <button
                type="button"
                onClick={confirmReject}
                disabled={!rejectEnabled}
                className="px-3 py-1.5 text-xs font-semibold rounded-md bg-red-600 text-white hover:bg-red-500 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
              >
                Confirm reject
              </button>
              <button
                type="button"
                onClick={() => {
                  setRejectOpen(false);
                  setRejectReason('');
                }}
                className="px-3 py-1.5 text-xs font-semibold rounded-md border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
              >
                Cancel
              </button>
            </div>
          </div>
        )}
      </footer>

      {/* Proposed diff — same overlay as the repair review, proposal-flavoured.
          No onRefresh: the card owns no fetch, so there is nothing to re-probe. */}
      <RepairDiffModal
        open={diffOpen}
        decisionMode
        meta={{
          snapshotName: proposal.id,
          stage: 'remediation',
          createdAt: proposal.created_at,
        }}
        diffs={diffFiles}
        history={[]}
        onClose={() => setDiffOpen(false)}
        onAccept={requestApprove}
      />

      {/* T10 — dangerous blast radius: restate the concrete counts before the apply
          fires. ConfirmDialog lands focus on CANCEL — the destructive label never
          auto-focuses (its own contract, ui/ConfirmDialog.tsx:45-58). */}
      <ConfirmDialog
        isOpen={confirmApproveOpen}
        onClose={() => setConfirmApproveOpen(false)}
        onConfirm={confirmApprove}
        variant="danger"
        title="Apply these changes?"
        description={
          <>
            Restating the blast radius: {dangerFacts.join(' · ')}. Approving queues the
            apply immediately.
          </>
        }
        confirmLabel="Apply changes"
      />
    </article>
  );
};

export { RemediationProposalCard };
export default RemediationProposalCard;
