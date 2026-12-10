// SPDX-License-Identifier: MPL-2.0
/**
 * U1.9 — the review queue never confuses "broken" with "quiet", ages its rows,
 * admits when nobody owns one, and jumps to the artifact it belongs to.
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

import HumanReviewQueuePage from '../pages/HumanReviewQueuePage';
import { workflowService } from '../workflowService';
import { REVIEW_SLA_THRESHOLD_HOURS, formatWaitingAge, isPastReviewSla } from '../utils/reviewQueue';

vi.mock('react-hot-toast', () => ({
  default: Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() }),
}));
vi.mock('../workflowService', () => ({
  workflowService: { getPipelines: vi.fn() },
}));

const hoursAgo = (hours: number) => new Date(Date.now() - hours * 60 * 60 * 1000).toISOString();

const sessionsPayload = (sessions: unknown[]) => ({
  data: { sessions, total: sessions.length, limit: 100, offset: 0 },
});

function renderQueue() {
  return render(
    <MemoryRouter initialEntries={['/human-review']}>
      <HumanReviewQueuePage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('three distinct states', () => {
  it('shows a skeleton while the request is in flight', () => {
    let settle: (value: unknown) => void = () => undefined;
    (workflowService.getPipelines as any).mockReturnValue(new Promise((resolve) => { settle = resolve; }));

    renderQueue();
    expect(screen.getByTestId('review-loading-state')).toBeInTheDocument();
    expect(screen.queryByTestId('review-empty-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('review-error-state')).not.toBeInTheDocument();

    settle(sessionsPayload([]));
  });

  it('reports a failed fetch as an ERROR with a Retry — never as an empty queue', async () => {
    const user = userEvent.setup();
    (workflowService.getPipelines as any).mockRejectedValue(
      Object.assign(new Error('Bad Request'), { statusCode: 400 }),
    );

    renderQueue();

    const errorState = await screen.findByTestId('review-error-state');
    expect(errorState).toHaveTextContent(/couldn't load the review queue \(400/i);
    expect(errorState).toHaveTextContent(/Bad Request/i);
    expect(screen.queryByTestId('review-empty-state')).not.toBeInTheDocument();
    expect(screen.queryByText(/nice and calm/i)).not.toBeInTheDocument();

    // Retry actually re-issues the request.
    (workflowService.getPipelines as any).mockResolvedValue(sessionsPayload([]));
    await user.click(screen.getByTestId('review-retry-button'));
    await waitFor(() => expect(screen.getByTestId('review-empty-state')).toBeInTheDocument());
    expect((workflowService.getPipelines as any).mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it('shows the calm empty state only for a genuinely empty queue', async () => {
    (workflowService.getPipelines as any).mockResolvedValue(sessionsPayload([]));
    renderQueue();

    const empty = await screen.findByTestId('review-empty-state');
    expect(empty).toHaveTextContent('No reviews waiting — nice and calm');
    expect(within(empty).getByTestId('review-empty-runs-link')).toHaveAttribute('href', '/pipelines');
    expect(screen.queryByTestId('review-error-state')).not.toBeInTheDocument();
  });

  it('stops asking the API for a status it would reject with a 400', async () => {
    (workflowService.getPipelines as any).mockResolvedValue(sessionsPayload([]));
    renderQueue();
    await screen.findByTestId('review-empty-state');

    const call = (workflowService.getPipelines as any).mock.calls.at(-1)[0] ?? {};
    expect(call.status).toBeUndefined();
    expect(call.limit).toBe(100);
  });

  it('keeps only sessions that are genuinely waiting on a human', async () => {
    (workflowService.getPipelines as any).mockResolvedValue(
      sessionsPayload([
        { id: 'rv-1', prompt: 'Approve the IAM change', status: 'HUMAN_REVIEW', created_at: hoursAgo(2) },
        { id: 'rv-2', prompt: 'Clarify the region', status: 'CLARIFY', created_at: hoursAgo(3) },
        { id: 'rv-3', prompt: 'Already shipped', status: 'COMPLETED', created_at: hoursAgo(4) },
        { id: 'rv-4', prompt: 'Still coding', status: 'CODING', created_at: hoursAgo(5) },
      ]),
    );
    renderQueue();

    expect(await screen.findByTestId('review-row-rv-1')).toBeInTheDocument();
    expect(screen.getByTestId('review-row-rv-2')).toBeInTheDocument();
    expect(screen.queryByTestId('review-row-rv-3')).not.toBeInTheDocument();
    expect(screen.queryByTestId('review-row-rv-4')).not.toBeInTheDocument();
  });
});

describe('SLA timers and ownership', () => {
  it('ages each row and flags anything past the 24h threshold', async () => {
    (workflowService.getPipelines as any).mockResolvedValue(
      sessionsPayload([
        { id: 'fresh', prompt: 'Fresh review', status: 'HUMAN_REVIEW', created_at: hoursAgo(2.2) },
        { id: 'stale', prompt: 'Stale review', status: 'HUMAN_REVIEW', created_at: hoursAgo(25) },
      ]),
    );
    renderQueue();

    await screen.findByTestId('review-row-fresh');
    expect(screen.getByTestId('review-age-fresh')).toHaveTextContent('waiting 2h 12m');
    expect(screen.queryByTestId('review-sla-chip-fresh')).not.toBeInTheDocument();

    expect(screen.getByTestId('review-sla-chip-stale')).toHaveTextContent(
      new RegExp(`past ${REVIEW_SLA_THRESHOLD_HOURS}h SLA`),
    );
    expect(screen.getByTestId('review-age-stale')).toHaveTextContent('waiting 1d 1h');
  });

  it('exports the threshold so the rule has one source of truth', () => {
    expect(REVIEW_SLA_THRESHOLD_HOURS).toBe(24);
    expect(isPastReviewSla(hoursAgo(25))).toBe(true);
    expect(isPastReviewSla(hoursAgo(2))).toBe(false);
    expect(formatWaitingAge(hoursAgo(0.5))).toBe('30m');
    expect(formatWaitingAge('garbage')).toBeNull();
  });

  it('says "Unassigned" instead of drawing a person who does not exist', async () => {
    (workflowService.getPipelines as any).mockResolvedValue(
      sessionsPayload([
        { id: 'solo', prompt: 'Nobody owns this', status: 'HUMAN_REVIEW', created_at: hoursAgo(1) },
        { id: 'owned', prompt: 'Someone owns this', status: 'HUMAN_REVIEW', created_at: hoursAgo(1), assigned_to: 'dana@example.com' },
      ]),
    );
    renderQueue();

    await screen.findByTestId('review-row-solo');
    expect(screen.getByTestId('review-assignee-solo')).toHaveTextContent('Unassigned');
    expect(screen.getByTestId('review-assignee-owned')).toHaveTextContent('dana@example.com');
  });

  it('links every row to the run it belongs to', async () => {
    (workflowService.getPipelines as any).mockResolvedValue(
      sessionsPayload([{ id: 'jump-me', prompt: 'Jump', status: 'ESCALATE', created_at: hoursAgo(1) }]),
    );
    renderQueue();

    const link = await screen.findByTestId('review-jump-link-jump-me');
    expect(link.closest('a')).toBe(link);
    expect(link).toHaveAttribute('href', '/pipelines/jump-me');
  });
});

describe('no fabricated identities', () => {
  it('contains no placeholder session id in the page source', () => {
    const source = fs.readFileSync(path.resolve(__dirname, '../pages/HumanReviewQueuePage.tsx'), 'utf8');
    expect(source).not.toContain('abc123');
    expect(source).not.toMatch(/placeholder[- ]?id/i);
  });
});
