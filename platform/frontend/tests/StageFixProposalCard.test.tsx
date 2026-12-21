// SPDX-License-Identifier: MPL-2.0
/**
 * T8 — safety calibration for StageFixProposalCard (mirrors
 * RemediationProposalCard.safety.test.tsx assertion style).
 *
 * Contract pinned here: the card NEVER mutates by itself. Mounting, selecting
 * or deselecting hunks fires NO save/rerun callback; onAcceptAll fires exactly
 * once per click and only with ≥1 selected hunk; ONLY the explicit Reject
 * button fires onRejectProposal (never onAcceptAll/onClose); Esc/close are a
 * dismiss WITHOUT deciding (onClose only, no rejection); disabled primaries
 * always carry a reason. Stale and capped render visually distinct panels
 * — capped is a hand-back with ZERO AI buttons.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';

import StageFixProposalCard from '../components/StageFixProposalCard';
import type { StageFixProposalCardProps } from '../components/StageFixProposalCard';
import type { StageFixProposal } from '../services/stageFixService';

const HUNK_A = [
  '@@ -1,3 +1,4 @@',
  ' resource "aws_s3_bucket" "b" {',
  '-  acl = "public-read"',
  '+  acl = "private"',
  ' }',
].join('\n');

const HUNK_B = [
  '@@ -5,1 +6,2 @@',
  '   tags = {}',
  '+  Name = "fixed"',
].join('\n');

const makeProposal = (overrides: Partial<StageFixProposal> = {}): StageFixProposal => ({
  proposal_id: 'sf-42',
  hunks: [
    { file: 'main.tf', hunk_text: HUNK_A, base_sha: 'sha-a' },
    { file: 'main.tf', hunk_text: HUNK_B, base_sha: 'sha-b' },
  ],
  attempt: 1,
  max_attempts: 3,
  ...overrides,
});

const renderCard = (overrides: Partial<StageFixProposalCardProps> = {}) => {
  const props: StageFixProposalCardProps = {
    proposal: makeProposal(),
    error: null,
    stale: false,
    capped: false,
    tool: 'opentofu',
    stage: 'validate',
    busy: null,
    errorExcerpt: 'main.tf:3: unclosed configuration block',
    history: [],
    onAcceptHunk: vi.fn(),
    onRejectHunk: vi.fn(),
    onAcceptAll: vi.fn(),
    onRejectProposal: vi.fn(),
    onEditInEditor: vi.fn(),
    onRefreshContext: vi.fn(),
    onClose: vi.fn(),
    ...overrides,
  };
  render(<StageFixProposalCard {...props} />);
  return props;
};

describe('StageFixProposalCard — render states', () => {
  it('renders an aria-busy skeleton while no proposal exists yet', () => {
    renderCard({ proposal: null, busy: null });
    const skeleton = screen.getByTestId('stagefix-skeleton');
    expect(skeleton.getAttribute('aria-busy')).toBe('true');
    expect(screen.queryByTestId('stagefix-card')).toBeNull();
  });

  it('renders the ready state: attempt chip, error excerpt, per-hunk rows', () => {
    renderCard();
    expect(screen.getByTestId('stagefix-attempt-chip').textContent).toContain('1/3');
    expect(screen.getByTestId('stagefix-error-excerpt').textContent).toContain('unclosed');
    expect(screen.getByTestId('stagefix-hunk-row-0')).toBeTruthy();
    expect(screen.getByTestId('stagefix-hunk-row-1')).toBeTruthy();
    // Inline diff rows (NOT monaco): +/- lines rendered as text.
    expect(screen.getByTestId('stagefix-diff-line-0-2').textContent).toContain('acl = "public-read"');
    expect(screen.getByTestId('stagefix-edit-in-editor-0')).toBeTruthy();
  });

  it('error state wins over everything else (server wording only)', () => {
    renderCard({ error: 'model produced unparseable patch' });
    const panel = screen.getByRole('alert');
    expect(panel.textContent).toContain('model produced unparseable patch');
    expect(screen.queryByTestId('stagefix-accept-all')).toBeNull();
    expect(screen.queryByTestId('stagefix-hunk-row-0')).toBeNull();
  });

  it('stale renders an amber banner + Refresh and disables the primary with a reason', () => {
    const props = renderCard({ stale: true });
    expect(screen.getByTestId('stagefix-stale-banner').textContent).toContain(
      'The file changed since this proposal was drafted.'
    );
    const acceptAll = screen.getByTestId('stagefix-accept-all');
    expect((acceptAll as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId('stagefix-primary-reason').textContent).toMatch(/stale/i);
    fireEvent.click(acceptAll);
    expect(props.onAcceptAll).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId('stagefix-refresh'));
    expect(props.onRefreshContext).toHaveBeenCalledTimes(1);
  });

  it('capped is an honest hand-back: no AI buttons, guidance text, history visible', () => {
    renderCard({
      capped: true,
      history: [
        { attempt: 1, outcome: 'failed re-run' },
        { attempt: 2, outcome: 'failed re-run' },
      ],
    });
    const handback = screen.getByTestId('stagefix-capped');
    expect(handback.textContent).toContain('AI could not fix this in 3 attempts');
    expect(screen.getByTestId('stagefix-history').textContent).toContain('attempt 1: failed re-run');
    expect(screen.getByTestId('stagefix-history').textContent).toContain('attempt 2: failed re-run');
    // Read-only diff retained for review.
    expect(screen.getByTestId('stagefix-hunk-row-0')).toBeTruthy();
    // ZERO AI action buttons in the hand-back state.
    expect(screen.queryByTestId('stagefix-accept-all')).toBeNull();
    expect(screen.queryByTestId('stagefix-reject')).toBeNull();
    expect(screen.queryByTestId('stagefix-try-again')).toBeNull();
    expect(screen.queryByTestId('stagefix-edit-in-editor-0')).toBeNull();
  });
});

describe('StageFixProposalCard — mutation safety (the core)', () => {
  it('mounting fires NO mutating callback', () => {
    const props = renderCard();
    expect(props.onAcceptAll).not.toHaveBeenCalled();
    expect(props.onRejectProposal).not.toHaveBeenCalled();
    expect(props.onRefreshContext).not.toHaveBeenCalled();
    expect(props.onEditInEditor).not.toHaveBeenCalled();
  });

  it('toggling hunk selection fires ONLY the toggle callbacks — never accept/reject', () => {
    const props = renderCard();
    // All hunks default to selected → clicking Accept toggles OFF (reject side).
    fireEvent.click(screen.getByTestId('stagefix-hunk-accept-0'));
    expect(props.onRejectHunk).toHaveBeenCalledWith(0);
    expect(props.onAcceptHunk).not.toHaveBeenCalled();
    // Clicking again toggles back ON.
    fireEvent.click(screen.getByTestId('stagefix-hunk-accept-0'));
    expect(props.onAcceptHunk).toHaveBeenCalledWith(0);
    // Still NOTHING mutating.
    expect(props.onAcceptAll).not.toHaveBeenCalled();
    expect(props.onRejectProposal).not.toHaveBeenCalled();
  });

  it('"Edit in editor" jumps without applying (never triggers accept)', () => {
    const props = renderCard();
    fireEvent.click(screen.getByTestId('stagefix-edit-in-editor-1'));
    expect(props.onEditInEditor).toHaveBeenCalledWith(1);
    expect(props.onAcceptAll).not.toHaveBeenCalled();
  });

  it('Accept all fires exactly once per click', () => {
    const props = renderCard();
    const button = screen.getByTestId('stagefix-accept-all');
    expect((button as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(button);
    fireEvent.click(button);
    expect(props.onAcceptAll).toHaveBeenCalledTimes(2); // exactly one PER click
  });

  it('Accept all is disabled (with reason) when zero hunks are selected', () => {
    const props = renderCard();
    // Deselect both hunks via their toggle buttons (each click toggles OFF).
    fireEvent.click(screen.getByTestId('stagefix-hunk-accept-0'));
    fireEvent.click(screen.getByTestId('stagefix-hunk-accept-1'));
    const button = screen.getByTestId('stagefix-accept-all');
    expect((button as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId('stagefix-primary-reason').textContent).toMatch(/at least one hunk/i);
    fireEvent.click(button);
    expect(props.onAcceptAll).not.toHaveBeenCalled();
  });

  it('Accept all is disabled while busy, carrying the busy reason', () => {
    renderCard({ busy: 'rerun' });
    const button = screen.getByTestId('stagefix-accept-all');
    expect((button as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId('stagefix-primary-reason').textContent).toMatch(/re-running/i);
  });

  it('Reject button fires onRejectProposal only — never onAcceptAll, never onClose', () => {
    const props = renderCard();
    fireEvent.click(screen.getByTestId('stagefix-reject'));
    expect(props.onRejectProposal).toHaveBeenCalledTimes(1);
    expect(props.onAcceptAll).not.toHaveBeenCalled();
    expect(props.onClose).not.toHaveBeenCalled();
  });

  it('Esc = dismiss without deciding: onClose fires, onRejectProposal NEVER does', () => {
    const props = renderCard();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(props.onClose).toHaveBeenCalledTimes(1);
    expect(props.onRejectProposal).not.toHaveBeenCalled();
    expect(props.onAcceptAll).not.toHaveBeenCalled();
  });

  it('header X close also dismisses without deciding (no rejection)', () => {
    const props = renderCard();
    fireEvent.click(screen.getByTestId('stagefix-close'));
    expect(props.onClose).toHaveBeenCalledTimes(1);
    expect(props.onRejectProposal).not.toHaveBeenCalled();
  });

  it('status pill shows proposed for a ready proposal (data-phase mirrors it)', () => {
    renderCard();
    expect(screen.getByTestId('stagefix-card').getAttribute('data-phase')).toBe('proposed');
    expect(screen.getByTestId('proposal-status').textContent?.trim()).toBe('proposed');
  });

  it('status pill shows applying while busy=rerun (data-phase mirrors it)', () => {
    renderCard({ busy: 'rerun' });
    expect(screen.getByTestId('stagefix-card').getAttribute('data-phase')).toBe('applying');
    expect(screen.getByTestId('proposal-status').textContent?.trim()).toBe('applying');
  });

  it('open-in-chat hatch fires onOpenInChat when provided', () => {
    const onOpenInChat = vi.fn();
    const props = renderCard({ onOpenInChat });
    fireEvent.click(screen.getByTestId('proposal-open-chat'));
    expect(onOpenInChat).toHaveBeenCalledTimes(1);
    expect(props.onAcceptAll).not.toHaveBeenCalled();
    expect(props.onRejectProposal).not.toHaveBeenCalled();
    expect(props.onClose).not.toHaveBeenCalled();
  });

  it('open-in-chat hatch is ABSENT when onOpenInChat is omitted', () => {
    renderCard();
    expect(screen.queryByTestId('proposal-open-chat')).toBeNull();
  });

  it('reopened phase offers an explicit "Try another fix" click-through', () => {
    const props = renderCard({ onTryAgain: vi.fn() });
    const tryAgain = screen.getByTestId('stagefix-try-again');
    expect(tryAgain.textContent).toContain('2/3');
    fireEvent.click(tryAgain);
    expect(props.onTryAgain).toHaveBeenCalledTimes(1);
    expect(props.onAcceptAll).not.toHaveBeenCalled();
  });
});

afterEach(() => {
  cleanup();
});
