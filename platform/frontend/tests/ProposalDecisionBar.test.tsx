// SPDX-License-Identifier: MPL-2.0
/**
 * T8 — contract pins for the shared ProposalDecisionBar footer.
 *
 * Pinned here: (1) each of the FOUR status words renders verbatim for its
 * `status` (proposed/applying/applied/rejected — the vocabulary is exact);
 * (2) each button fires ONLY its own callback — in particular Reject is the
 * sole refusal path and never triggers Accept or Close, and Close (dismiss)
 * never triggers Reject; (3) Open-in-chat renders ONLY when `onOpenInChat`
 * is provided and fires nothing else; (4) Accept is disabled by `busy` OR
 * `acceptDisabled`.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';

import ProposalDecisionBar from '../components/ProposalDecisionBar';
import type { ProposalDecisionBarProps, ProposalStatus } from '../components/ProposalDecisionBar';

const renderBar = (overrides: Partial<ProposalDecisionBarProps> = {}) => {
  const props: ProposalDecisionBarProps = {
    status: 'proposed',
    busy: null,
    onAccept: vi.fn(),
    onReject: vi.fn(),
    onClose: vi.fn(),
    ...overrides,
  };
  render(<ProposalDecisionBar {...props} />);
  return props;
};

describe('ProposalDecisionBar — status vocabulary', () => {
  it.each(['proposed', 'applying', 'applied', 'rejected'] as ProposalStatus[])(
    'renders the EXACT word "%s" for status=%s',
    (word) => {
      renderBar({ status: word });
      expect(screen.getByTestId('proposal-status').textContent?.trim()).toBe(word);
    }
  );

  it('renders exactly ONE status pill per bar', () => {
    renderBar();
    expect(screen.getAllByTestId('proposal-status')).toHaveLength(1);
  });
});

describe('ProposalDecisionBar — callback wiring', () => {
  it('Accept fires ONLY onAccept', () => {
    const props = renderBar();
    fireEvent.click(screen.getByTestId('proposal-accept'));
    expect(props.onAccept).toHaveBeenCalledTimes(1);
    expect(props.onReject).not.toHaveBeenCalled();
    expect(props.onClose).not.toHaveBeenCalled();
  });

  it('Reject fires ONLY onReject — never onAccept and never onClose', () => {
    const props = renderBar();
    fireEvent.click(screen.getByTestId('proposal-reject'));
    expect(props.onReject).toHaveBeenCalledTimes(1);
    expect(props.onAccept).not.toHaveBeenCalled();
    expect(props.onClose).not.toHaveBeenCalled();
  });

  it('Close (ghost X) fires ONLY onClose — dismiss is NOT a rejection', () => {
    const props = renderBar();
    fireEvent.click(screen.getByTestId('proposal-close'));
    expect(props.onClose).toHaveBeenCalledTimes(1);
    expect(props.onReject).not.toHaveBeenCalled();
    expect(props.onAccept).not.toHaveBeenCalled();
  });

  it('custom accept/reject labels render as the accessible button text', () => {
    renderBar({ acceptLabel: 'Approve', rejectLabel: 'Deny' });
    expect(screen.getByTestId('proposal-accept').textContent).toBe('Approve');
    expect(screen.getByTestId('proposal-reject').textContent).toBe('Deny');
  });

  it('testid overrides are honored (C3 legacy-selector guard)', () => {
    renderBar({ acceptTestId: 'stagefix-accept-all', rejectTestId: 'stagefix-reject' });
    expect(screen.getByTestId('stagefix-accept-all')).toBeTruthy();
    expect(screen.getByTestId('stagefix-reject')).toBeTruthy();
  });
});

describe('ProposalDecisionBar — open-in-chat hatch', () => {
  it('fires ONLY onOpenInChat when provided', () => {
    const onOpenInChat = vi.fn();
    const props = renderBar({ onOpenInChat });
    fireEvent.click(screen.getByTestId('proposal-open-chat'));
    expect(onOpenInChat).toHaveBeenCalledTimes(1);
    expect(props.onAccept).not.toHaveBeenCalled();
    expect(props.onReject).not.toHaveBeenCalled();
    expect(props.onClose).not.toHaveBeenCalled();
  });

  it('is ABSENT when onOpenInChat is omitted', () => {
    renderBar();
    expect(screen.queryByTestId('proposal-open-chat')).toBeNull();
  });
});

describe('ProposalDecisionBar — Accept gating', () => {
  it('is enabled by default', () => {
    renderBar();
    expect((screen.getByTestId('proposal-accept') as HTMLButtonElement).disabled).toBe(false);
  });

  it.each(['request', 'save', 'rerun'] as const)('is disabled while busy=%s', (busy) => {
    renderBar({ busy });
    expect((screen.getByTestId('proposal-accept') as HTMLButtonElement).disabled).toBe(true);
  });

  it('is disabled by acceptDisabled (stale/capped/zero-selection channel)', () => {
    const props = renderBar({ acceptDisabled: true });
    const button = screen.getByTestId('proposal-accept') as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    expect(props.onAccept).not.toHaveBeenCalled();
  });

  it('renders NO Reject button when onReject is omitted', () => {
    renderBar({ onReject: undefined });
    expect(screen.queryByTestId('proposal-reject')).toBeNull();
  });
});

afterEach(() => {
  cleanup();
});
