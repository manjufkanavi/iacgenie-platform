// SPDX-License-Identifier: MPL-2.0
/**
 * RepairDiffModal — human decision point for an AI self-repair cycle (VFY-1.4).
 *
 * Shows WHAT the repair changed (retained snapshot vs. the sandbox right now),
 * lets the operator Accept / Revert / Retry, and keeps the run ledger visible so
 * the outcome is auditable. Every number on screen originates from a server
 * field; the only prose is chrome.
 *
 * The already-shipped {@link DiffPanel} renders the summary counts — this modal
 * is its first consumer.
 *
 * VARIANT: `decisionMode` retargets the same shell at a remediation-proposal
 * decision (F7.11) — the header reads "Remediation proposal", the footer
 * becomes the shared ProposalDecisionBar (Approve / Reject / Close / Open in
 * chat), and the repair-cycle Retry/Revert controls drop out because a
 * proposal has neither. Everything else (diff pane, file picker) is identical,
 * so there is ONE diff-review overlay in the app.
 *
 * T8 DECISION CONTRACT: `onClose` (Esc/backdrop/X) is a DISMISS WITHOUT
 * DECIDING — no audit log, the proposal stays pending/recoverable. The word
 * "rejected" belongs exclusively to `onReject` (the explicit footer button,
 * the ONLY audited refusal path).
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Check, Play, RefreshCw, RotateCcw, X } from 'lucide-react';

// NOTE: no @monaco-editor/react DiffEditor here on purpose — its model
// re-creation on prop churn trips monaco's dispose/reset race during repair
// re-probes. MonacoDiffPreview keeps one stable model pair instead.
import MonacoDiffPreview from './MonacoDiffPreview';

import { DiffPanel } from './DiffPanel';
import ProposalDecisionBar from '../components/ProposalDecisionBar';
import { mapToDiffResources } from './repairDiffUtils';
import type { RepairFileDiff } from './repairDiffUtils';
import { getLanguageFromExtension } from '../ui/monaco-themes';
import type { GeneratedFile } from '../types';

export interface RepairAttemptMeta {
  snapshotName: string;
  stage: string;
  attempt?: number;
  createdAt?: string | null;
}

export interface RepairHistoryRow {
  id: string;
  stage: string;
  attempt: number;
  status: string;
  exit_code: number | null;
  duration_ms: number | null;
  created_at: string | null;
}

export interface RepairDiffModalProps {
  open: boolean;
  sessionId?: string;
  themeMode?: 'dark' | 'light';
  meta: RepairAttemptMeta | null;
  /** null => still loading; [] => probed and found nothing different. */
  diffs: RepairFileDiff[] | null;
  history: RepairHistoryRow[];
  busy?: 'revert' | 'retry' | null;
  /**
   * Proposal-decision flavour (F7.11): proposal title, "Approve" as the single
   * affirmative action, and no Retry/Revert (a proposal is not a repair run).
   * Omitted ⇒ classic repair-review behaviour, byte-for-byte as before.
   */
  decisionMode?: boolean;
  /** Dismiss WITHOUT deciding (no audit; proposal state preserved). NOT a rejection. */
  onClose: () => void;
  onAccept: () => void;
  /** decisionMode only: explicit Reject — the ONLY audited refusal of the proposal. */
  onReject?: () => void;
  /** decisionMode only: escape hatch inside the modal — hand the problem to chat. */
  onOpenInChat?: () => void;
  /** Optional so decision-mode callers (proposals) need not invent a no-op. */
  onRevert?: () => void;
  onRetry?: () => void;
  /** Optional for the same reason: a caller with nothing to re-probe omits it. */
  onRefresh?: () => void;
}

const LANGUAGE_OF_PATH = (path: string): string =>
  getLanguageFromExtension({ name: path, language: '', content: '' } as GeneratedFile);

const statusClasses = (status: string): string => {
  const normalized = status.toLowerCase();
  if (normalized === 'success' || normalized === 'ok' || normalized === 'passed') {
    return 'text-emerald-600 dark:text-emerald-400';
  }
  if (normalized === 'failed' || normalized === 'error') return 'text-red-600 dark:text-red-400';
  if (normalized === 'running' || normalized === 'started') return 'text-blue-600 dark:text-blue-400';
  return 'text-slate-500 dark:text-slate-400';
};

const dash = (value: number | string | null | undefined): string =>
  value === null || value === undefined || value === '' ? '—' : String(value);

const RepairDiffModal: React.FC<RepairDiffModalProps> = ({
  open,
  sessionId,
  themeMode = 'dark',
  meta,
  diffs,
  history,
  busy = null,
  decisionMode = false,
  onClose,
  onAccept,
  onReject,
  onOpenInChat,
  onRevert,
  onRetry,
  onRefresh,
}) => {
  const [selectedPath, setSelectedPath] = useState<string | null>(null);

  const list = useMemo(() => (Array.isArray(diffs) ? diffs : []), [diffs]);

  // Selection follows the data: an unknown/stale path falls back to the first diff.
  const selected = useMemo(() => {
    if (list.length === 0) return null;
    if (selectedPath) {
      const hit = list.find((diff) => diff.path === selectedPath);
      if (hit) return hit;
    }
    return list[0];
  }, [list, selectedPath]);

  const resources = useMemo(() => mapToDiffResources(list), [list]);

  const handleKeyDown = useCallback(
    (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    },
    [onClose]
  );

  useEffect(() => {
    if (!open) return undefined;
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [open, handleKeyDown]);

  if (!open) return null;

  const loading = meta === null && diffs === null;
  const rows = Array.isArray(history) ? history : [];

  return (
    <div
      className="fixed inset-0 z-[80] flex items-center justify-center bg-slate-900/60 backdrop-blur-sm p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={decisionMode ? 'Remediation proposal' : 'Repair diff'}
        onClick={(event) => event.stopPropagation()}
        className="w-full max-w-6xl max-h-[92vh] overflow-y-auto rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl flex flex-col"
      >
        {/* Header */}
        <div className="flex items-start justify-between gap-4 px-5 py-3 border-b border-slate-200 dark:border-slate-700">
          <div className="min-w-0">
            <h2 className="text-sm font-bold text-slate-900 dark:text-slate-100 truncate">
              {decisionMode ? (
                'Remediation proposal'
              ) : (
                <>AI repair{meta && meta.stage ? ` — ${meta.stage}` : ''}</>
              )}
            </h2>
            <p className="mt-0.5 text-xs font-mono text-slate-500 dark:text-slate-400 truncate">
              {meta ? (
                <>
                  {meta.snapshotName}
                  {typeof meta.attempt === 'number' ? ` · attempt ${meta.attempt}` : ''}
                  {meta.createdAt ? ` · ${meta.createdAt}` : ''}
                </>
              ) : (
                <span>
                  {sessionId ? `session ${sessionId}` : 'no snapshot metadata yet'}
                </span>
              )}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close repair diff"
            className="p-1.5 rounded-md text-slate-500 hover:text-slate-900 dark:hover:text-slate-100 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
          >
            <X size={16} />
          </button>
        </div>

        {/* Body */}
        <div className="px-5 py-4 space-y-4">
          {loading && (
            <p className="py-10 text-center text-sm text-slate-500 dark:text-slate-400 animate-pulse">
              Loading repair history…
            </p>
          )}

          {!loading && diffs !== null && diffs.length === 0 && (
            <p className="py-10 text-center text-sm text-slate-500 dark:text-slate-400">
              No content differences against the retained snapshots.
            </p>
          )}

          {!loading && diffs !== null && diffs.length > 0 && (
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              {/* Left: reused plan-summary component */}
              <DiffPanel
                resources={resources}
                selectedResource={selected ? selected.path : undefined}
                onResourceSelect={(address) => setSelectedPath(address)}
                className="lg:max-h-[420px] lg:overflow-y-auto"
              />

              {/* Right: file picker + Monaco diff of the chosen file */}
              <div className="min-w-0 space-y-2">
                <div className="flex flex-col gap-1 max-h-32 overflow-y-auto">
                  {list.map((diff) => (
                    <button
                      key={diff.path}
                      type="button"
                      aria-label={`Show diff for ${diff.path}`}
                      onClick={() => setSelectedPath(diff.path)}
                      className={`flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-md border text-left transition-colors ${
                        selected && selected.path === diff.path
                          ? 'border-orange-500 bg-orange-500/10'
                          : 'border-slate-200 dark:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800'
                      }`}
                    >
                      <span className="text-xs font-mono text-slate-700 dark:text-slate-300 truncate">
                        {diff.path}
                      </span>
                      <span className="shrink-0 text-xs font-mono">
                        <span className="text-emerald-600 dark:text-emerald-400">+{diff.added}</span>
                        <span className="mx-1 text-slate-500 dark:text-slate-400">·</span>
                        <span className="text-red-600 dark:text-red-400">−{diff.removed}</span>
                      </span>
                    </button>
                  ))}
                </div>

                {selected && (
                  <MonacoDiffPreview
                    height="320px"
                    language={LANGUAGE_OF_PATH(selected.path)}
                    theme={themeMode === 'dark' ? 'iacgenieHclDark' : 'iacgenieHclLight'}
                    original={selected.before}
                    modified={selected.after}
                  />
                )}
              </div>
            </div>
          )}

          {/* History ledger */}
          <div className="rounded-lg border border-slate-200 dark:border-slate-700 overflow-hidden">
            <div className="px-3 py-2 bg-slate-50 dark:bg-slate-800/50 border-b border-slate-200 dark:border-slate-700">
              <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                Run history
              </h3>
            </div>
            {rows.length === 0 ? (
              <p className="px-3 py-3 text-xs text-slate-500 dark:text-slate-400">
                No runs recorded for this session yet.
              </p>
            ) : (
              <table className="w-full text-xs">
                <thead>
                  <tr className="text-left text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">
                    <th className="px-3 py-1.5 font-semibold">Stage</th>
                    <th className="px-3 py-1.5 font-semibold">Attempt</th>
                    <th className="px-3 py-1.5 font-semibold">Status</th>
                    <th className="px-3 py-1.5 font-semibold">Exit</th>
                    <th className="px-3 py-1.5 font-semibold">Duration (ms)</th>
                    <th className="px-3 py-1.5 font-semibold">Created</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {rows.map((row) => (
                    <tr key={row.id}>
                      <td className="px-3 py-1.5 font-mono text-slate-700 dark:text-slate-300">
                        {dash(row.stage)}
                      </td>
                      <td className="px-3 py-1.5 font-mono text-slate-600 dark:text-slate-400">
                        {dash(row.attempt)}
                      </td>
                      <td className={`px-3 py-1.5 font-mono font-semibold ${statusClasses(row.status)}`}>
                        {dash(row.status)}
                      </td>
                      <td className="px-3 py-1.5 font-mono text-slate-600 dark:text-slate-400">
                        {dash(row.exit_code)}
                      </td>
                      <td className="px-3 py-1.5 font-mono text-slate-600 dark:text-slate-400">
                        {dash(row.duration_ms)}
                      </td>
                      <td className="px-3 py-1.5 font-mono text-slate-500 dark:text-slate-400">
                        {dash(row.created_at)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>

        {/* Footer */}
        <div className="flex flex-wrap items-center justify-end gap-2 px-5 py-3 border-t border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900/60">
          {decisionMode ? (
            /* T8 — shared decision footer: Approve (accept) / Reject (the ONLY
               audited refusal) / Close (dismiss, no audit) / Open in chat. */
            <ProposalDecisionBar
              status="proposed"
              busy={null}
              onAccept={onAccept}
              acceptLabel="Approve"
              onReject={onReject}
              onClose={onClose}
              onOpenInChat={onOpenInChat}
              acceptDisabled={busy !== null}
            />
          ) : (
            <>
              {/* Only offer a control somebody wired up: an inert Refresh lies. */}
              {onRefresh && (
                <button
                  type="button"
                  onClick={onRefresh}
                  className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
                >
                  <RefreshCw size={12} />
                  Refresh
                </button>
              )}
              <button
                type="button"
                onClick={() => onRetry?.()}
                disabled={busy === 'retry' || !onRetry}
                className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-blue-600 text-white hover:bg-blue-500 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
              >
                <Play size={12} />
                {busy === 'retry' ? 'Retrying…' : 'Retry'}
              </button>
              <button
                type="button"
                onClick={() => onRevert?.()}
                disabled={busy === 'revert' || !onRevert}
                className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-red-600 text-white hover:bg-red-500 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
              >
                <RotateCcw size={12} />
                {busy === 'revert' ? 'Reverting…' : 'Revert'}
              </button>
              <button
                type="button"
                onClick={onAccept}
                className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-emerald-600 text-white hover:bg-emerald-500 transition-colors"
              >
                <Check size={12} />
                Accept
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
};

export default RepairDiffModal;
