// SPDX-License-Identifier: MPL-2.0
/**
 * AiAssistantPanel (campaign T6) — the props-driven contract: transcript rows,
 * patch-proposal cards wired to caller-owned Accept/Reject handlers, and the
 * composer's onAsk path incl. the askDisabled gate. The panel fetches nothing
 * and fakes nothing — tests assert exactly what bubbles up.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';

import AiAssistantPanel from '../ui/ide/AiAssistantPanel';
import type { AiConversationRow } from '../ui/ide/AiAssistantPanel';
import type { RemediationProposal } from '../services/remediationService';
import type { StageFixProposalSummary } from '../services/stageFixService';

const CONVERSATION: AiConversationRow[] = [
  { id: 'm1', role: 'user', text: 'Fix everything safe to fix automatically.' },
  { id: 'm2', role: 'system', text: 'Proposing 1 patch — review the diff below.' },
];

const PROPOSAL: RemediationProposal = {
  id: 'prop-1',
  project_id: 'proj-1',
  drift_event_id: null,
  status: 'drafted',
  title: 'Patch · CKV2_AWS_5 — restrict SSH ingress',
  summary: 'Replace 0.0.0.0/0 with the VPC CIDR.',
  diff_files: [
    {
      path: 'main.tf',
      before: '  cidr_blocks = ["0.0.0.0/0"]',
      after: '  cidr_blocks = ["10.0.0.0/16"]',
      added: 1,
      removed: 1,
    },
  ],
  impacted_resources: [],
  gates: [],
  blast_radius: null,
  rollback_plan: null,
  change_windows: null,
  emergency_roles: [],
  created_by_agent: 'remediation-agent',
  created_at: '2024-01-01T00:00:00Z',
  approved_by: null,
  approved_at: null,
  window_ok: null,
};

const STAGE_FIX_CHIP: StageFixProposalSummary = {
  proposalId: 'sf-1',
  tool: 'opentofu',
  stage: 'validate',
  attempt: 1,
  maxAttempts: 3,
  phase: 'proposed',
};

describe('AiAssistantPanel', () => {
  it('renders the root panel testid', () => {
    render(<AiAssistantPanel conversation={[]} onAsk={vi.fn()} />);
    expect(screen.getByTestId('ai-assistant-panel')).toBeInTheDocument();
  });

  it('renders transcript rows for user and system messages', () => {
    render(<AiAssistantPanel conversation={CONVERSATION} onAsk={vi.fn()} />);
    const userRow = screen.getByTestId('ai-message-m1');
    const systemRow = screen.getByTestId('ai-message-m2');
    expect(userRow).toHaveAttribute('data-role', 'user');
    expect(systemRow).toHaveAttribute('data-role', 'system');
    expect(userRow).toHaveTextContent('Fix everything safe to fix automatically.');
    expect(systemRow).toHaveTextContent(
      'Proposing 1 patch — review the diff below.'
    );
  });

  it('renders a patch-proposal-card with an inline diff for a remediation proposal', () => {
    render(
      <AiAssistantPanel conversation={[]} proposals={[PROPOSAL]} onAsk={vi.fn()} />
    );
    const card = screen.getByTestId('patch-proposal-card');
    expect(within(card).getByText(/restrict SSH ingress/)).toBeInTheDocument();
    // Unified diff is rendered in a mono <pre> with the changed lines.
    const pre = card.querySelector('pre');
    expect(pre).not.toBeNull();
    expect(pre?.textContent).toContain('-  cidr_blocks = ["0.0.0.0/0"]');
    expect(pre?.textContent).toContain('+  cidr_blocks = ["10.0.0.0/16"]');
  });

  it('Accept calls onAccept with the proposal; Reject calls onReject', () => {
    const onAccept = vi.fn();
    const onReject = vi.fn();
    render(
      <AiAssistantPanel
        conversation={[]}
        proposals={[PROPOSAL]}
        onAsk={vi.fn()}
        onAccept={onAccept}
        onReject={onReject}
      />
    );
    const card = screen.getByTestId('patch-proposal-card');
    fireEvent.click(within(card).getByRole('button', { name: /accept/i }));
    expect(onAccept).toHaveBeenCalledTimes(1);
    expect(onAccept).toHaveBeenCalledWith(PROPOSAL);

    fireEvent.click(within(card).getByRole('button', { name: /reject/i }));
    expect(onReject).toHaveBeenCalledTimes(1);
    expect(onReject.mock.calls[0]).toEqual([PROPOSAL]); // reason omitted
  });

  it('renders stage-fix chips as honest no-diff patch-proposal-cards', () => {
    const onAccept = vi.fn();
    render(
      <AiAssistantPanel
        conversation={[]}
        stageFixProposals={[STAGE_FIX_CHIP]}
        onAsk={vi.fn()}
        onAccept={onAccept}
      />
    );
    const card = screen.getByTestId('patch-proposal-card');
    expect(within(card).getByTestId('patch-proposal-no-diff')).toBeInTheDocument();
    expect(within(card).getByText(/attempt 1\/3/)).toBeInTheDocument();
    fireEvent.click(within(card).getByRole('button', { name: /accept/i }));
    expect(onAccept).toHaveBeenCalledWith(STAGE_FIX_CHIP);
  });

  it('disables decision buttons when no handler is wired (no fake apply)', () => {
    render(
      <AiAssistantPanel conversation={[]} proposals={[PROPOSAL]} onAsk={vi.fn()} />
    );
    const card = screen.getByTestId('patch-proposal-card');
    expect(
      within(card).getByRole('button', { name: /accept/i })
    ).toBeDisabled();
    expect(within(card).getByRole('button', { name: /reject/i })).toBeDisabled();
  });

  it('composer submit calls onAsk with the typed text and clears the input', () => {
    const onAsk = vi.fn();
    render(<AiAssistantPanel conversation={[]} onAsk={onAsk} />);
    const input = screen.getByTestId('ai-composer-input');
    fireEvent.change(input, { target: { value: '/explain this finding' } });
    fireEvent.submit(screen.getByTestId('ai-composer'));
    expect(onAsk).toHaveBeenCalledTimes(1);
    expect(onAsk).toHaveBeenCalledWith('/explain this finding');
    expect(input).toHaveValue('');
  });

  it('askDisabled disables the input and the send button', () => {
    const onAsk = vi.fn();
    render(
      <AiAssistantPanel
        conversation={[]}
        onAsk={onAsk}
        askDisabled
      />
    );
    const input = screen.getByTestId('ai-composer-input');
    expect(input).toBeDisabled();
    const send = screen.getByTestId('ai-composer-send');
    expect(send).toBeDisabled();
    fireEvent.change(input, { target: { value: 'hello' } });
    fireEvent.submit(screen.getByTestId('ai-composer'));
    expect(onAsk).not.toHaveBeenCalled();
  });

  it('shows visual-only hint chips /fix /explain /scan', () => {
    render(<AiAssistantPanel conversation={[]} onAsk={vi.fn()} />);
    const hints = screen.getByTestId('ai-composer-hints');
    for (const hint of ['/fix', '/explain', '/scan']) {
      expect(hints).toHaveTextContent(hint);
    }
  });
});
