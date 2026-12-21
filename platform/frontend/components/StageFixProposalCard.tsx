// SPDX-License-Identifier: MPL-2.0
/**
 * StageFixProposalCard — the human decision surface of the T8 bounded
 * stage-fix loop ("Fix with AI" on a failed stage chip).
 *
 * PRESENTATIONAL BY DESIGN (RemediationProposalCard doctrine): this component
 * performs NO fetching and NEVER mutates anything by itself. Every state is
 * visually distinct:
 *   • error           → role="alert" red panel carrying the server's own words;
 *   • proposal null   → aria-busy skeleton ("Drafting fix…") — never fabricated;
 *   • ready           → inline diff rows (NOT monaco) + per-hunk toggles;
 *   • stale           → amber banner, AI actions disabled WITH a reason;
 *   • capped          → honest hand-back: no AI buttons, manual guidance.
 *
 * SAFETY DOCTRINE: the ONLY mutating click is `onAcceptAll`. Selecting or
 * deselecting hunks, rejecting, closing and "Edit in editor" NEVER trigger a
 * save or a re-run (pinned in tests/StageFixProposalCard.test.tsx). Disabled
 * controls always carry the reason underneath them.
 *
 * DECISION VOCABULARY (T8): close/dismiss (Esc/X) is NOT a refusal — it fires
 * onClose and the proposal stays pending/recoverable. The word "rejected" is
 * reserved exclusively for the explicit Reject button (the only audited path).
 */
import React, { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, Loader2, RotateCcw, Sparkles, X } from 'lucide-react';

import type { ToolId } from '../constants/stagePipelines';
import type { StageFixProposal } from '../services/stageFixService';
import { hunkStartLine, parseHunkLines } from '../pipeline/hunkApply';
import ProposalDecisionBar from './ProposalDecisionBar';
import type { ProposalStatus } from './ProposalDecisionBar';

export interface StageFixAttemptRow {
  attempt: number;
  outcome: string;
}

export interface StageFixProposalCardProps {
  /** null ⇒ loading skeleton (a proposal is never fabricated). */
  proposal: StageFixProposal | null;
  /** Truthy ⇒ error state wins over EVERYTHING else (server's own words). */
  error?: string | null;
  /** 409 STAGE_FIX_STALE_CONTEXT — banner + refresh, AI actions disabled. */
  stale?: boolean;
  /** 409 STAGE_FIX_ATTEMPT_CAP_EXCEEDED — honest hand-back state. */
  capped?: boolean;
  tool: ToolId;
  stage: string;
  busy?: 'request' | 'save' | 'rerun' | null;
  /** Verbatim stage failure shown as a mono excerpt in the ready header. */
  errorExcerpt?: string | null;
  /** Prior rounds of the same (tool, stage) loop, shown in the capped hand-back. */
  history?: StageFixAttemptRow[];
  /** Toggle selection ONLY — no mutation happens inside this component. */
  onAcceptHunk: (index: number) => void;
  /** Toggle selection ONLY — no mutation happens inside this component. */
  onRejectHunk: (index: number) => void;
  /** 'Accept all hunks & re-run {stage}' — the ONLY mutating click. */
  onAcceptAll: () => void;
  /** Explicit Reject button ⇒ audited refusal (the ONLY refusal path), buffers untouched. */
  onRejectProposal: () => void;
  /** Jump to file+hunk range WITHOUT applying. */
  onEditInEditor: (hunkIndex: number) => void;
  /** 'Refresh context & retry' (stale banner): recompute sha, re-POST same attempt. */
  onRefreshContext: () => void;
  /** 'Try another fix' after a failed auto re-run (reopened phase). Optional. */
  onTryAgain?: () => void;
  /** Escape hatch INSIDE the card: hand the problem to chat. Optional. */
  onOpenInChat?: () => void;
  /** Esc/backdrop/X ⇒ dismiss WITHOUT deciding (no audit; proposal stays pending). */
  onClose: () => void;
}

const DIFF_LINE_CLASS: Record<string, string> = {
  add: 'bg-[var(--theme-ok-bg)] text-[var(--theme-ok)]',
  del: 'bg-[var(--theme-err-bg)] text-[var(--theme-err)]',
  ctx: 'text-slate-500 dark:text-slate-400',
  header: 'text-[var(--theme-info)] font-semibold',
};

const AMBER_BANNER =
  'rounded-md border border-amber-300 dark:border-amber-800 bg-amber-50 dark:bg-amber-950/30 px-3 py-2 text-xs text-amber-800 dark:text-amber-200';

const MUTED_REASON = 'mt-1 text-[11px] text-slate-500 dark:text-slate-400';

const StageFixProposalCard: React.FC<StageFixProposalCardProps> = ({
  proposal,
  error = null,
  stale = false,
  capped = false,
  tool,
  stage,
  busy = null,
  errorExcerpt = null,
  history = [],
  onAcceptHunk,
  onRejectHunk,
  onAcceptAll,
  onRejectProposal,
  onEditInEditor,
  onRefreshContext,
  onTryAgain,
  onOpenInChat,
  onClose,
}) => {
  // Selection is LOCAL display state only — it never mutates anything.
  // null ⇒ "all hunks selected" (the default when a proposal arrives).
  const [selection, setSelection] = useState<Set<number> | null>(null);
  const proposalKey = proposal?.proposal_id ?? null;

  // A new proposal resets the toggle state; this effect NEVER triggers I/O.
  useEffect(() => {
    setSelection(null);
  }, [proposalKey]);

  const selectedCount = useMemo(() => {
    if (!proposal) return 0;
    if (selection === null) return proposal.hunks.length;
    return selection.size;
  }, [proposal, selection]);

  // Esc = dismiss without deciding (proposal stays pending; no audit log).
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [onClose]);

  const isSelected = (index: number): boolean =>
    selection === null ? true : selection.has(index);

  // Every hunk button TOGGLES the local selection; the parent is notified so
  // it can mirror the choice into its apply-set. Neither path mutates buffers.
  const toggle = (index: number): void => {
    const currentlySelected = isSelected(index);
    setSelection((prev) => {
      const next = new Set(
        prev ?? Array.from({ length: proposal?.hunks.length ?? 0 }, (_, i) => i),
      );
      if (currentlySelected) next.delete(index);
      else next.add(index);
      return next;
    });
    if (currentlySelected) onRejectHunk(index);
    else onAcceptHunk(index);
  };

  // --- error state wins over everything -----------------------------------
  if (error) {
    return (
      <div
        role="alert"
        data-testid="stagefix-error"
        className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
      >
        <div className="w-full max-w-xl rounded-lg border border-red-300 dark:border-red-800 bg-white dark:bg-slate-900 shadow-xl">
          <div className="flex items-start gap-2 px-4 py-3">
            <AlertTriangle size={16} className="mt-0.5 shrink-0 text-red-600 dark:text-red-400" aria-hidden="true" />
            <p className="flex-1 min-w-0 break-words text-sm text-red-700 dark:text-red-300">{error}</p>
            <button
              type="button"
              onClick={onClose}
              aria-label="Dismiss stage-fix error"
              data-testid="stagefix-error-close"
              className="shrink-0 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200"
            >
              <X size={14} />
            </button>
          </div>
        </div>
      </div>
    );
  }

  // --- loading skeleton (never a fabricated proposal) ----------------------
  // Stale/capped states render their own panels even before a proposal exists.
  if (!proposal && !busy && !stale && !capped) {
    return (
      <div
        data-testid="stagefix-skeleton"
        aria-busy="true"
        className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
      >
        <div className="w-full max-w-xl rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-xl px-4 py-6">
          <div className="flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400">
            <Loader2 size={14} className="animate-spin" aria-hidden="true" />
            Drafting fix…
          </div>
          <div className="mt-4 space-y-2" aria-hidden="true">
            <div className="h-3 w-2/3 rounded bg-slate-200 dark:bg-slate-700" />
            <div className="h-3 w-1/2 rounded bg-slate-200 dark:bg-slate-700" />
            <div className="h-3 w-3/4 rounded bg-slate-200 dark:bg-slate-700" />
          </div>
        </div>
      </div>
    );
  }

  const maxAttempts = proposal?.max_attempts ?? 3;
  const attempt = proposal?.attempt ?? 1;
  const readOnly = stale || capped;
  const primaryDisabled = readOnly || busy !== null || selectedCount === 0;

  // T8 vocabulary: the card can only honestly show proposed/applying — the
  // terminal applied/rejected words are panel-owned (C5 documented divergence).
  const decisionStatus: ProposalStatus =
    busy === 'save' || busy === 'rerun' ? 'applying' : 'proposed';

  let primaryReason: string | null = null;
  if (capped) primaryReason = `AI attempts exhausted (${maxAttempts}/${maxAttempts}).`;
  else if (stale) primaryReason = 'Context is stale — refresh before accepting.';
  else if (busy === 'request') primaryReason = 'Waiting for the proposal draft…';
  else if (busy === 'save') primaryReason = 'Applying hunks and saving…';
  else if (busy === 'rerun') primaryReason = 'Re-running the stage…';
  else if (selectedCount === 0) primaryReason = 'Select at least one hunk to apply.';

  return (
    <div
      data-testid="stagefix-card"
      data-phase={decisionStatus}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`Stage fix proposal for ${tool} ${stage}`}
        className="w-full max-w-2xl max-h-[80vh] flex flex-col rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-xl"
      >
        {/* header */}
        <div className="flex items-center gap-2 px-4 py-3 border-b border-slate-200 dark:border-slate-700 shrink-0">
          <Sparkles size={14} className="text-orange-500 shrink-0" aria-hidden="true" />
          <span className="text-sm font-semibold text-slate-700 dark:text-slate-200">
            {tool} · {stage}
          </span>
          <span
            data-testid="stagefix-attempt-chip"
            className="px-1.5 py-0.5 rounded-full text-[10px] font-bold border bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-900"
          >
            attempt {attempt}/{maxAttempts}
          </span>
          {busy && (
            <span className="inline-flex items-center gap-1 text-[11px] text-slate-500 dark:text-slate-400">
              <Loader2 size={11} className="animate-spin" aria-hidden="true" />
              {busy === 'request' ? 'Drafting…' : busy === 'save' ? 'Saving…' : 'Re-running…'}
            </span>
          )}
          <button
            type="button"
            onClick={onClose}
            aria-label="Close stage-fix proposal"
            data-testid="stagefix-close"
            className="ml-auto shrink-0 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200"
          >
            <X size={14} />
          </button>
        </div>

        <div className="flex-1 min-h-0 overflow-y-auto px-4 py-3 space-y-3">
          {/* stale banner */}
          {stale && (
            <div data-testid="stagefix-stale-banner" className={AMBER_BANNER}>
              <div className="flex items-center gap-2">
                <AlertTriangle size={13} className="shrink-0" aria-hidden="true" />
                <span className="flex-1">The file changed since this proposal was drafted.</span>
                <button
                  type="button"
                  onClick={onRefreshContext}
                  data-testid="stagefix-refresh"
                  className="inline-flex items-center gap-1 rounded border border-amber-400 dark:border-amber-700 px-2 py-1 text-[11px] font-semibold hover:bg-amber-100 dark:hover:bg-amber-900/40"
                >
                  <RotateCcw size={11} aria-hidden="true" />
                  Refresh context &amp; retry
                </button>
              </div>
            </div>
          )}

          {/* capped hand-back */}
          {capped && (
            <div
              data-testid="stagefix-capped"
              className="rounded-md border border-slate-300 dark:border-slate-600 bg-slate-50 dark:bg-slate-800/60 px-3 py-2 text-xs text-slate-700 dark:text-slate-300"
            >
              <p className="font-semibold">
                AI could not fix this in {maxAttempts} attempts — edit the file manually or ask in chat
                (/fix).
              </p>
              {history.length > 0 && (
                <ul className="mt-2 space-y-1" data-testid="stagefix-history">
                  {history.map((row) => (
                    <li key={row.attempt} className="text-[11px] text-slate-500 dark:text-slate-400">
                      attempt {row.attempt}: {row.outcome}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {/* error excerpt */}
          {errorExcerpt && (
            <pre
              data-testid="stagefix-error-excerpt"
              className="max-h-32 overflow-auto rounded-md border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/60 px-3 py-2 text-[11px] font-mono whitespace-pre-wrap text-[var(--theme-err)]"
            >
              {errorExcerpt}
            </pre>
          )}

          {/* per-hunk inline diff rows */}
          {proposal?.hunks.map((hunk, index) => {
            const lines = parseHunkLines(hunk.hunk_text);
            const start = hunkStartLine(hunk.hunk_text);
            const selected = isSelected(index);
            return (
              <div
                key={`${hunk.file}-${index}`}
                data-testid={`stagefix-hunk-row-${index}`}
                className={`rounded-md border px-2 py-2 ${
                  selected
                    ? 'border-emerald-300 dark:border-emerald-800'
                    : 'border-slate-200 dark:border-slate-700 opacity-60'
                }`}
              >
                <div className="flex items-center gap-2 pb-1.5">
                  <span className="text-[11px] font-mono text-slate-500 dark:text-slate-400 truncate">
                    {hunk.file}
                    {start !== null ? `:${start}` : ''}
                  </span>
                  <span className="ml-auto flex items-center gap-1.5">
                    <button
                      type="button"
                      aria-pressed={selected}
                      data-testid={`stagefix-hunk-accept-${index}`}
                      onClick={() => toggle(index)}
                      className={`rounded px-2 py-0.5 text-[11px] font-semibold border ${
                        selected
                          ? 'bg-emerald-50 text-emerald-700 border-emerald-300 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-800'
                          : 'bg-slate-50 text-slate-500 border-slate-200 dark:bg-slate-800 dark:text-slate-400 dark:border-slate-700'
                      }`}
                    >
                      {selected ? 'Accepted' : 'Accept'}
                    </button>
                    <button
                      type="button"
                      aria-pressed={!selected}
                      data-testid={`stagefix-hunk-reject-${index}`}
                      onClick={() => toggle(index)}
                      className={`rounded px-2 py-0.5 text-[11px] font-semibold border ${
                        !selected
                          ? 'bg-red-50 text-red-700 border-red-300 dark:bg-red-950/40 dark:text-red-300 dark:border-red-800'
                          : 'bg-slate-50 text-slate-500 border-slate-200 dark:bg-slate-800 dark:text-slate-400 dark:border-slate-700'
                      }`}
                    >
                      {!selected ? 'Rejected' : 'Reject'}
                    </button>
                    {!readOnly && (
                      <button
                        type="button"
                        data-testid={`stagefix-edit-in-editor-${index}`}
                        onClick={() => onEditInEditor(index)}
                        className="rounded px-2 py-0.5 text-[11px] text-slate-500 dark:text-slate-400 hover:text-slate-700 dark:hover:text-slate-200"
                      >
                        Edit in editor
                      </button>
                    )}
                  </span>
                </div>
                <div className="overflow-auto rounded bg-slate-950/[0.03] dark:bg-slate-950/40" data-testid={`stagefix-diff-${index}`}>
                  {lines.map((line, lineIndex) => (
                    <div
                      key={lineIndex}
                      data-testid={`stagefix-diff-line-${index}-${lineIndex}`}
                      className={`px-2 font-mono text-[11px] leading-5 whitespace-pre ${DIFF_LINE_CLASS[line.kind]}`}
                    >
                      {line.kind === 'add' ? '+' : line.kind === 'del' ? '-' : line.kind === 'header' ? '' : ' '}
                      {line.text}
                    </div>
                  ))}
                </div>
              </div>
            );
          })}
        </div>

        {/* footer */}
        <div className="shrink-0 border-t border-slate-200 dark:border-slate-700 px-4 py-3">
          {!capped && !stale && onTryAgain && (
            <button
              type="button"
              data-testid="stagefix-try-again"
              disabled={busy !== null}
              onClick={onTryAgain}
              className="w-full mb-2 rounded-md border border-orange-300 dark:border-orange-800 bg-orange-50 dark:bg-orange-950/30 px-3 py-2 text-sm font-semibold text-orange-700 dark:text-orange-300 hover:bg-orange-100 dark:hover:bg-orange-900/40 disabled:opacity-50"
            >
              Try another fix (attempt {Math.min(attempt + 1, maxAttempts)}/{maxAttempts})
            </button>
          )}
          {!capped && (
            <>
              <ProposalDecisionBar
                status={decisionStatus}
                busy={busy}
                onAccept={onAcceptAll}
                onReject={onRejectProposal}
                onClose={onClose}
                onOpenInChat={onOpenInChat}
                acceptLabel={`Accept all hunks & re-run ${stage}`}
                acceptTestId="stagefix-accept-all"
                rejectTestId="stagefix-reject"
                acceptDisabled={primaryDisabled}
              />
              {primaryDisabled && primaryReason && (
                <p className={MUTED_REASON} data-testid="stagefix-primary-reason">
                  {primaryReason}
                </p>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
};

export default StageFixProposalCard;
