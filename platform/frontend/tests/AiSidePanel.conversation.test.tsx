// SPDX-License-Identifier: MPL-2.0
/**
 * T10 — AiSidePanel conversation rail restructure tests.
 * Covers: onAsk wiring + conversation bubbles, PLAN SUMMARY chips/approval
 * pill, absence of the removed ACTION TRAIL, and the surviving stage-fix chips.
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import AiSidePanel from '../ui/AiSidePanel';
import type { StageFixProposalSummary } from '../services/stageFixService';

describe('AiSidePanel conversation rail (T10)', () => {
  it('Ask composer fires onAsk', async () => {
    const onAsk = vi.fn();
    render(<AiSidePanel onAsk={onAsk} />);
    await userEvent.type(screen.getByTestId('ai-ask-input'), 'add an S3 bucket');
    await userEvent.click(screen.getByTestId('ai-ask-send'));
    expect(onAsk).toHaveBeenCalledWith('add an S3 bucket');
  });

  it('renders user and system rows with per-message testids', () => {
    render(
      <AiSidePanel
        conversation={[
          { id: 'm1', role: 'user', text: 'add an S3 bucket' },
          { id: 'm2', role: 'system', text: 'Request sent to the AI pipeline — watch the Logs tab for progress.' },
        ]}
        onAsk={() => undefined}
      />,
    );
    expect(screen.getByTestId('ai-msg-m1')).toHaveTextContent('add an S3 bucket');
    expect(screen.getByTestId('ai-msg-m2')).toHaveTextContent('Request sent to the AI pipeline');
  });

  it('user ask appends a bubble through the parent-driven conversation', async () => {
    // Parent-driven re-render mirrors GeneratorUI's onAsk handler contract.
    let seq = 0;
    const Harness = () => {
      const [msgs, setMsgs] = useState<Array<{ id: string; role: 'user' | 'system'; text: string }>>([]);
      return (
        <AiSidePanel
          conversation={msgs}
          onAsk={(p) => setMsgs((m) => [...m, { id: `rail-${++seq}`, role: 'user', text: p }])}
        />
      );
    };
    render(<Harness />);
    expect(screen.getByTestId('ai-conversation')).toHaveTextContent(/ask the ai to modify the stack/i);
    await userEvent.type(screen.getByTestId('ai-ask-input'), 'scale the db up');
    await userEvent.click(screen.getByTestId('ai-ask-send'));
    expect(screen.getByTestId('ai-conversation')).toHaveTextContent('scale the db up');
    expect(screen.queryByText(/ask the ai to modify the stack/i)).toBeNull();
  });

  it('plan summary renders impact chips and the awaiting-approval pill', () => {
    render(
      <AiSidePanel
        planSummary={{ add: 2, change: 1, destroy: 0, approved: false }}
        onAsk={() => undefined}
      />,
    );
    const summary = screen.getByTestId('ai-plan-summary');
    expect(summary).toHaveTextContent('+2');
    expect(summary).toHaveTextContent('~1');
    expect(summary).toHaveTextContent('−0');
    expect(summary).toHaveTextContent('Awaiting approval');
  });

  it('plan summary flips to Approved when the gate passed', () => {
    render(
      <AiSidePanel
        planSummary={{ add: 2, change: 1, destroy: 0, approved: true }}
        onAsk={() => undefined}
      />,
    );
    expect(screen.getByTestId('ai-plan-summary')).toHaveTextContent('Approved');
  });

  it('no plan summary block renders when the prop is null', () => {
    render(<AiSidePanel planSummary={null} onAsk={() => undefined} />);
    expect(screen.queryByTestId('ai-plan-summary')).toBeNull();
  });

  it('the removed action trail never renders', () => {
    render(
      <AiSidePanel
        conversation={[{ id: 'm1', role: 'user', text: 'hello' }]}
        planSummary={{ add: 1, change: 0, destroy: 0, approved: true }}
        onAsk={() => undefined}
      />,
    );
    expect(screen.queryAllByTestId('ai-action-trail')).toHaveLength(0);
  });

  it('stage-fix chips still render alongside the conversation rail', () => {
    const stageFixProposals: StageFixProposalSummary[] = [
      { proposalId: 'p1', tool: 'ansible', stage: 'lint', attempt: 1, maxAttempts: 3, phase: 'proposed' },
    ];
    render(
      <AiSidePanel
        stageFixProposals={stageFixProposals}
        conversation={[{ id: 'm1', role: 'user', text: 'fix lint' }]}
        onAsk={() => undefined}
      />,
    );
    expect(screen.getByTestId('ai-stage-fix-chip-ansible-lint')).toBeInTheDocument();
    expect(screen.getByTestId('ai-msg-m1')).toHaveTextContent('fix lint');
  });
});
