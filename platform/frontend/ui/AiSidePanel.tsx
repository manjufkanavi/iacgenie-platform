// SPDX-License-Identifier: MPL-2.0
/**
 * AiSidePanel — right rail of the approved "AI Infra IDE v2" workspace
 * (design reference: iacgenie-monaco-ai-ide-v2.html, aside#aiPanel).
 *
 * Mock sections, kept honest (no fabricated transcripts):
 *   - ai-head: "AI Assistant" + CONTEXT-AWARE badge + live context chips
 *     (active file · provider · CM tool · pipeline stage);
 *   - aiAudit: AI ACTION TRAIL — real pipeline events (validationLogs fed by
 *     addLog) rendered as timestamped status rows; empty state when quiet;
 *   - aiInputRow: "Ask" composer wired to the SAME iterate flow as the main
 *     prompt bar (onAsk -> handleIterate), disabled while a run is live.
 */
import React, { useState } from 'react';
import { Send, Sparkles } from 'lucide-react';

import type { StageFixPhase, StageFixProposalSummary } from '../services/stageFixService';

export interface IdeAuditLine {
  /** ISO timestamp from ValidationStepLog. */
  ts: string;
  stage: string;
  status: 'running' | 'success' | 'error' | 'retrying';
  message: string;
}

interface AiSidePanelProps {
  /** Live context chips, e.g. ['main.tf', 'AWS', 'ansible', 'plan']. */
  ctxChips?: string[];
  /** T8: structured stage-fix loop chips (empty ⇒ nothing rendered). */
  stageFixProposals?: StageFixProposalSummary[];
  auditLines?: IdeAuditLine[];
  onAsk?: (prompt: string) => void;
  askDisabled?: boolean;
  askLoading?: boolean;
  className?: string;
}

const STATUS_DOT: Record<IdeAuditLine['status'], string> = {
  running: 'bg-sky-500',
  success: 'bg-emerald-500',
  error: 'bg-red-500',
  retrying: 'bg-amber-500',
};

/** T8 stage-fix phase vocabulary — same dot palette as the audit trail. */
const STAGE_FIX_PHASE_DOT: Record<StageFixPhase, string> = {
  proposed: 'bg-sky-500',
  verifying: 'bg-sky-500 animate-pulse',
  passed: 'bg-emerald-500',
  reopened: 'bg-amber-500',
  capped: 'bg-red-500',
  stale: 'bg-slate-400',
  rejected: 'bg-slate-400',
};

const AiSidePanel: React.FC<AiSidePanelProps> = ({
  ctxChips = [],
  stageFixProposals = [],
  auditLines = [],
  onAsk,
  askDisabled = false,
  askLoading = false,
  className = '',
}) => {
  const [draft, setDraft] = useState('');

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const v = draft.trim();
    if (!v || askDisabled || askLoading || !onAsk) return;
    onAsk(v);
    setDraft('');
  };

  return (
    <aside
      className={`flex-col min-h-0 border-l border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/60 ${className}`}
      data-testid="ai-side-panel"
    >
      {/* head */}
      <div className="px-4 py-3 border-b border-slate-200 dark:border-slate-800 shrink-0">
        <div className="flex items-center gap-2">
          <Sparkles size={14} className="text-orange-500 shrink-0" aria-hidden="true" />
          <span className="text-xs font-bold tracking-wide text-slate-700 dark:text-slate-200">AI Assistant</span>
          <span className="ml-auto px-1.5 py-0.5 rounded text-[9px] font-bold tracking-wider bg-orange-500/10 text-orange-600 dark:text-orange-400 border border-orange-400/40">
            CONTEXT-AWARE
          </span>
        </div>
        {ctxChips.length > 0 && (
          <div className="flex flex-wrap gap-1.5 mt-2" data-testid="ai-ctx-chips">
            {ctxChips.map((chip) => (
              <span
                key={chip}
                className="px-1.5 py-0.5 rounded-full bg-slate-100 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 text-[10px] font-mono text-slate-500 dark:text-slate-400 truncate max-w-[140px]"
              >
                {chip}
              </span>
            ))}
          </div>
        )}
      </div>

      {/* T8 — STAGE FIXES rail chips (structured view of the bounded loop).
          Empty ⇒ nothing rendered (the rail stays honest). */}
      {stageFixProposals.length > 0 && (
        <div className="px-4 pt-3 shrink-0" data-testid="ai-stage-fixes">
          <div className="text-[10px] font-bold tracking-widest text-slate-400 dark:text-slate-500 mb-2">
            STAGE FIXES
          </div>
          <ul className="space-y-1.5">
            {stageFixProposals.map((chip) => (
              <li
                key={`${chip.tool}/${chip.stage}`}
                data-testid={`ai-stage-fix-chip-${chip.tool}-${chip.stage}`}
                className="flex items-center gap-2 text-[11px] leading-snug"
              >
                <span
                  className={`w-1.5 h-1.5 rounded-full shrink-0 ${STAGE_FIX_PHASE_DOT[chip.phase] ?? 'bg-slate-400'}`}
                  aria-hidden="true"
                />
                <span className="font-mono text-slate-600 dark:text-slate-300 truncate">
                  {chip.tool}/{chip.stage}
                </span>
                <span className="text-slate-400 dark:text-slate-500">
                  · {chip.attempt}/{chip.maxAttempts}
                </span>
                <span className="ml-auto text-[10px] uppercase tracking-wide text-slate-400 dark:text-slate-500">
                  {chip.phase}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* AI ACTION TRAIL */}
      <div className="flex-1 min-h-0 overflow-y-auto px-4 py-3" data-testid="ai-action-trail">
        <div className="text-[10px] font-bold tracking-widest text-slate-400 dark:text-slate-500 mb-2">
          AI ACTION TRAIL
        </div>
        {auditLines.length === 0 ? (
          <p className="text-[11px] text-slate-400 dark:text-slate-500 italic">
            No pipeline events yet — stage activity will stream here.
          </p>
        ) : (
          <ul className="space-y-1.5">
            {auditLines.map((line, i) => (
              <li key={`${line.ts}-${i}`} className="flex items-start gap-2 text-[11px] leading-snug">
                <span className={`mt-1 w-1.5 h-1.5 rounded-full shrink-0 ${STATUS_DOT[line.status] ?? 'bg-slate-400'}`} aria-hidden="true" />
                <span className="min-w-0">
                  <span className="font-mono text-slate-400 dark:text-slate-500 mr-1.5">
                    {new Date(line.ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}
                  </span>
                  <span className="font-semibold text-slate-600 dark:text-slate-300 capitalize mr-1">{line.stage}</span>
                  <span className="text-slate-500 dark:text-slate-400 break-words">{line.message}</span>
                </span>
              </li>
            ))}
          </ul>
        )}
      </div>

      {/* ask composer */}
      <form onSubmit={submit} className="shrink-0 border-t border-slate-200 dark:border-slate-800 px-3 py-2.5">
        <div className="flex items-center gap-2">
          <input
            type="text"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            disabled={askDisabled || askLoading}
            placeholder="Ask AI to modify the stack…"
            aria-label="Ask AI"
            data-testid="ai-ask-input"
            className="flex-1 min-w-0 bg-slate-50 dark:bg-slate-800/60 border border-slate-200 dark:border-slate-700 rounded-lg px-2.5 py-1.5 text-xs text-slate-700 dark:text-slate-200 placeholder:text-slate-400 dark:placeholder:text-slate-500 outline-none focus:border-orange-400 focus:ring-1 focus:ring-orange-400/30 disabled:opacity-60"
          />
          <button
            type="submit"
            disabled={askDisabled || askLoading || !draft.trim()}
            className="shrink-0 inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-orange-500 hover:bg-orange-600 disabled:opacity-50 disabled:cursor-not-allowed text-white text-xs font-semibold transition-colors"
            data-testid="ai-ask-send"
          >
            {askLoading ? <Sparkles size={12} className="animate-spin" /> : <Send size={12} />}
            Ask
          </button>
        </div>
      </form>
    </aside>
  );
};

export default AiSidePanel;