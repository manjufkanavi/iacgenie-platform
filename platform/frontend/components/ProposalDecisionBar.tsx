// SPDX-License-Identifier: MPL-2.0
/**
 * ProposalDecisionBar — the SINGLE footer action bar shared by BOTH AI
 * proposal surfaces (T8): {@link StageFixProposalCard} and the security
 * `RepairDiffModal` (decisionMode).
 *
 * VOCABULARY CONTRACT: the status pill renders EXACTLY ONE of four words —
 * `proposed / applying / applied / rejected` — nothing else. The word
 * `rejected` is reserved EXCLUSIVELY for an explicit Reject click (the ONLY
 * audited refusal); Close/Esc/backdrop are a dismiss WITHOUT deciding and
 * must never log a refusal upstream.
 *
 * PRESENTATIONAL BY DESIGN: this component performs NO fetching and mutates
 * nothing itself — every button maps 1:1 onto a parent callback.
 */
import React from 'react';
import { Loader2, Sparkles, X } from 'lucide-react';

/** THE four-word decision vocabulary (exact renderings pinned in tests). */
export type ProposalStatus = 'proposed' | 'applying' | 'applied' | 'rejected';

export interface ProposalDecisionBarProps {
  /** The single status word rendered in the pill (token-colored). */
  status: ProposalStatus;
  /** In-flight work drives the spinner + disables Accept ('save'|'rerun'|'request'). */
  busy?: 'save' | 'rerun' | 'request' | null;
  /** The affirmative action — label varies per surface ("Apply fix" default). */
  onAccept: () => void;
  /** The ONLY audited refusal. Omit to hide the Reject button entirely. */
  onReject?: () => void;
  /** Dismiss WITHOUT deciding — no audit, proposal stays pending/recoverable. */
  onClose: () => void;
  /** Escape hatch INSIDE the card: hand the problem to chat. Rendered only when provided. */
  onOpenInChat?: () => void;
  acceptLabel?: string;
  rejectLabel?: string;
  /** Testid overrides keep legacy selectors green (C3 blast-radius guard). */
  acceptTestId?: string;
  rejectTestId?: string;
  /** Caller-side disable (stale/capped/zero-selection) layered on top of `busy`. */
  acceptDisabled?: boolean;
}

const STATUS_PILL_CLASS: Record<ProposalStatus, string> = {
  proposed:
    'bg-[var(--theme-info)]/10 text-[var(--theme-info)] border-[var(--theme-info)]/40',
  applying:
    'bg-[var(--theme-info)]/10 text-[var(--theme-info)] border-[var(--theme-info)]/40',
  applied:
    'bg-[var(--theme-ok-bg)] text-[var(--theme-ok)] border-[var(--theme-ok)]/40',
  rejected:
    'bg-[var(--theme-err-bg)] text-[var(--theme-err)] border-[var(--theme-err)]/40',
};

const ProposalDecisionBar: React.FC<ProposalDecisionBarProps> = ({
  status,
  busy = null,
  onAccept,
  onReject,
  onClose,
  onOpenInChat,
  acceptLabel = 'Apply fix',
  rejectLabel = 'Reject',
  acceptTestId = 'proposal-accept',
  rejectTestId = 'proposal-reject',
  acceptDisabled = false,
}) => {
  const acceptBusy = busy !== null;
  return (
    <div
      data-testid="proposal-decision-bar"
      data-status={status}
      className="flex flex-wrap items-center gap-2"
    >
      <span
        data-testid="proposal-status"
        className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide ${STATUS_PILL_CLASS[status]}`}
      >
        {(status === 'applying' || acceptBusy) && (
          <Loader2 size={10} className="animate-spin" aria-hidden="true" />
        )}
        {status}
      </span>
      <div className="ml-auto flex items-center gap-2">
        <button
          type="button"
          data-testid={acceptTestId}
          disabled={acceptBusy || acceptDisabled}
          onClick={onAccept}
          className="rounded-md bg-emerald-600 hover:bg-emerald-700 disabled:opacity-50 disabled:cursor-not-allowed px-3 py-2 text-sm font-semibold text-white"
        >
          {acceptLabel}
        </button>
        {onReject && (
          <button
            type="button"
            data-testid={rejectTestId}
            onClick={onReject}
            className="rounded-md border border-slate-300 dark:border-slate-600 px-3 py-2 text-sm font-semibold text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800"
          >
            {rejectLabel}
          </button>
        )}
        {onOpenInChat && (
          <button
            type="button"
            data-testid="proposal-open-chat"
            onClick={onOpenInChat}
            className="inline-flex items-center gap-1 rounded-md px-2 py-2 text-sm font-semibold text-slate-500 dark:text-slate-400 hover:bg-slate-50 dark:hover:bg-slate-800"
          >
            <Sparkles size={13} aria-hidden="true" />
            Open in chat
          </button>
        )}
        <button
          type="button"
          data-testid="proposal-close"
          onClick={onClose}
          aria-label="Close proposal"
          className="shrink-0 rounded-md p-2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200"
        >
          <X size={14} aria-hidden="true" />
        </button>
      </div>
    </div>
  );
};

export default ProposalDecisionBar;
