// SPDX-License-Identifier: MPL-2.0
/**
 * AiAssistantPanel — the IDE Pro shell's AI Assistant activity-bar panel
 * (campaign T6; design reference: iacgenie-ui-sketches 04-ide-pro `.ai-msgs`
 * bubbles, `.proposal` patch card, composer with /fix /explain /scan hints).
 *
 * Props-driven by contract: this panel NEVER fetches. The conversation uses
 * the shell's existing sidePanel row shape {id, role:'user'|'system', text}
 * (see ui/IdeWorkspaceShell.tsx / ui/AiSidePanel.tsx). Patch proposals are
 * rendered as inline unified-diff cards whose Accept/Reject bubble straight
 * up to the caller-owned `onAccept`/`onReject` — T9 wires those to
 * remediationService.approveProposal/rejectProposal (RemediationProposal) or
 * the stage-fix loop (StageFixProposalSummary).
 *
 * HONESTY RULE: no fabricated diffs and no fake "applied" states — a
 * StageFixProposalSummary rail chip carries no hunks, so its card renders an
 * honest "no diff content yet" note instead of invented lines. Missing
 * handlers render disabled controls with a visible reason.
 *
 * Theme discipline: styling exclusively via var(--theme-*) tokens; diffs in a
 * mono <pre> (added lines tinted --theme-ok-bg, removed --theme-err-bg).
 */
import React, { useState } from 'react';
import { Send, Sparkles } from 'lucide-react';

import type { RemediationProposal } from '../../services/remediationService';
import type { StageFixProposalSummary } from '../../services/stageFixService';
import DiffProposalCard from './DiffProposalCard';

export interface AiConversationRow {
  id: string;
  role: 'user' | 'system';
  text: string;
}

/** Any proposal the panel can surface as a patch-proposal card. */
export type AiPatchProposal = RemediationProposal | StageFixProposalSummary;

export interface AiAssistantPanelProps {
  /** Transcript rows — same shape as the shell's sidePanel.conversation. */
  conversation: AiConversationRow[];
  /** Guarded-remediation-loop proposals (full before/after payloads). */
  proposals?: RemediationProposal[];
  /** Bounded stage-fix loop rail chips (metadata only — no hunks). */
  stageFixProposals?: StageFixProposalSummary[];
  /** Composer submit → caller routes the prompt (T9 owns /fix /explain /scan). */
  onAsk: (prompt: string) => void;
  /** Accept routes through the caller's REAL approve/apply path (T9 wiring). */
  onAccept?: (proposal: AiPatchProposal) => void;
  /** Reject with an optional caller-chosen reason. */
  onReject?: (proposal: AiPatchProposal, reason?: string) => void;
  askDisabled?: boolean;
  askLoading?: boolean;
  className?: string;
}

/** Visual-only hint chips (routing lands in T9) — never buttons. */
const ASK_HINTS = ['/fix', '/explain', '/scan'];

const AiAssistantPanel: React.FC<AiAssistantPanelProps> = ({
  conversation,
  proposals = [],
  stageFixProposals = [],
  onAsk,
  onAccept,
  onReject,
  askDisabled = false,
  askLoading = false,
  className = '',
}) => {
  const [draft, setDraft] = useState('');

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const value = draft.trim();
    if (!value || askDisabled || askLoading) return;
    onAsk(value);
    setDraft('');
  };

  const sendBlocked = askDisabled || askLoading;

  return (
    <div
      className={`flex flex-col min-h-0 h-full ${className}`}
      data-testid="ai-assistant-panel"
      style={{ background: 'var(--theme-panel)', color: 'var(--theme-tx)' }}
    >
      {/* head */}
      <div
        className="px-3 py-2 border-b shrink-0 flex items-center gap-2"
        style={{ borderColor: 'var(--theme-line)' }}
      >
        <Sparkles size={13} aria-hidden="true" style={{ color: 'var(--theme-ai)' }} />
        <span
          className="text-xs font-bold tracking-wide"
          style={{ color: 'var(--theme-tx)' }}
        >
          AI Assistant
        </span>
      </div>

      {/* transcript + proposal cards (scrollable middle region) */}
      <div className="flex-1 min-h-0 overflow-y-auto px-3 py-3 space-y-3">
        {conversation.length === 0 && (
          <p className="text-[11px]" style={{ color: 'var(--theme-tx3)' }}>
            No messages yet — ask a question below.
          </p>
        )}
        {conversation.map((row) => (
          <div
            key={row.id}
            data-testid={`ai-message-${row.id}`}
            data-role={row.role}
            className={row.role === 'user' ? 'flex justify-end' : 'flex justify-start'}
          >
            <div
              className="max-w-[85%] rounded-lg px-3 py-2 text-xs leading-relaxed whitespace-pre-wrap"
              style={
                row.role === 'user'
                  ? { background: 'var(--theme-ai-soft)', color: 'var(--theme-tx)' }
                  : {
                      background: 'var(--theme-panel2)',
                      border: '1px solid var(--theme-line)',
                      color: 'var(--theme-tx2)',
                    }
              }
            >
              <div
                className="text-[9px] font-bold tracking-widest mb-1 uppercase"
                style={{ color: 'var(--theme-tx3)' }}
              >
                {row.role === 'user' ? 'You' : 'IaCGenie'}
              </div>
              {row.text}
            </div>
          </div>
        ))}

        {/* RemediationProposal cards — full before/after diff payloads. */}
        {proposals.map((proposal) => (
          <div key={proposal.id} data-testid="patch-proposal-card">
            <DiffProposalCard
              title={proposal.title}
              summary={proposal.summary || null}
              files={proposal.diff_files ?? []}
              onAccept={onAccept ? () => onAccept(proposal) : undefined}
              onReject={onReject ? () => onReject(proposal) : undefined}
              disabledHint="No decision handler wired yet — approval is unavailable."
            />
          </div>
        ))}

        {/* StageFixProposalSummary chips — metadata only; the card honestly
            reports that no diff content is embedded in the rail summary. */}
        {stageFixProposals.map((chip) => (
          <div
            key={`${chip.tool}/${chip.stage}/${chip.proposalId}`}
            data-testid="patch-proposal-card"
          >
            <DiffProposalCard
              title={`Stage fix · ${chip.tool}/${chip.stage}`}
              summary={`attempt ${chip.attempt}/${chip.maxAttempts} · ${chip.phase}`}
              files={[]}
              onAccept={onAccept ? () => onAccept(chip) : undefined}
              onReject={onReject ? () => onReject(chip) : undefined}
              disabledHint="No decision handler wired yet — approval is unavailable."
            />
          </div>
        ))}
      </div>

      {/* composer */}
      <form
        onSubmit={submit}
        className="shrink-0 px-3 py-2 border-t"
        style={{ borderColor: 'var(--theme-line)' }}
        data-testid="ai-composer"
      >
        <div
          className="flex items-center gap-2 rounded-lg border px-2 py-1.5"
          style={{ borderColor: 'var(--theme-line2)', background: 'var(--theme-bg)' }}
        >
          <input
            type="text"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            placeholder="Ask, or /fix /explain /scan…"
            disabled={askDisabled}
            aria-label="Ask the AI assistant"
            data-testid="ai-composer-input"
            className="flex-1 min-w-0 bg-transparent border-none outline-none text-xs"
            style={{ color: 'var(--theme-tx)' }}
          />
          <button
            type="submit"
            disabled={sendBlocked || draft.trim() === ''}
            aria-label="Send"
            data-testid="ai-composer-send"
            className="w-6 h-6 rounded-md grid place-items-center shrink-0 disabled:opacity-50 disabled:cursor-not-allowed"
            style={{ background: 'var(--theme-ai2)', color: 'var(--theme-bg)' }}
          >
            <Send size={11} aria-hidden="true" />
          </button>
        </div>
        <div
          className="mt-1.5 flex gap-2.5 font-mono text-[10px]"
          style={{ color: 'var(--theme-tx3)' }}
          data-testid="ai-composer-hints"
        >
          {ASK_HINTS.map((hint) => (
            <span key={hint}>{hint}</span>
          ))}
          <span>↵ send</span>
        </div>
      </form>
    </div>
  );
};

export default AiAssistantPanel;
export { AiAssistantPanel };
