// SPDX-License-Identifier: MPL-2.0
/**
 * U1.8 — the Runs board speaks human, navigates for real, and only promises a
 * retry it can actually perform.
 */
import React from 'react';
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import PipelineDashboardPage from '../pages/PipelineDashboardPage';
import { workflowService } from '../workflowService';

vi.mock('react-hot-toast', () => ({
  default: Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() }),
}));

// The page talks to the workflow service; everything here is canned, no network.
vi.mock('../workflowService', () => ({
  workflowService: { getPipelines: vi.fn() },
}));

const SESSIONS = [
  {
    id: 'sess-old',
    build_id: 'nightly-refresh',
    prompt: 'Nightly refresh of the staging VPC',
    status: 'COMPLETED',
    created_at: '2026-12-01T08:00:00Z',
    updated_at: '2026-12-01T09:00:00Z',
  },
  {
    id: 'sess-new',
    build_id: 's3-blog-images',
    prompt: 'S3 blog images',
    status: 'FAILED',
    created_at: '2026-12-09T08:00:00Z',
    updated_at: '2026-12-09T09:00:00Z',
  },
  {
    id: 'sess-review',
    build_id: 'iam-hardening',
    prompt: 'IAM hardening pass',
    status: 'HUMAN_REVIEW',
    created_at: '2026-12-05T08:00:00Z',
    updated_at: '2026-12-05T09:00:00Z',
  },
];

const LocationProbe: React.FC = () => {
  const location = useLocation();
  return <div data-testid="probe-pathname">{location.pathname}</div>;
};

function renderRuns(initialPath = '/pipelines') {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <Routes>
        <Route path="/pipelines" element={<><PipelineDashboardPage /><LocationProbe /></>} />
        <Route path="/pipelines/new" element={<div data-testid="probe-new-run" />} />
        <Route path="/pipelines/:id" element={<LocationProbe />} />
      </Routes>
    </MemoryRouter>,
  );
}

const respondWith = (sessions: unknown[] = SESSIONS, total?: number) => {
  (workflowService.getPipelines as any).mockResolvedValue({
    data: { sessions, total: total ?? sessions.length, limit: 20, offset: 0 },
  });
};

beforeEach(() => {
  vi.clearAllMocks();
});

describe('human labels', () => {
  it('names runs like sentences instead of raw ids or slashed dates', async () => {
    respondWith();
    renderRuns();

    expect(await screen.findByTestId('run-label-sess-new'))
      .toHaveTextContent('S3 blog images — failed 09 Dec');
    expect(screen.getByTestId('run-label-sess-old'))
      .toHaveTextContent('Nightly refresh of the staging VPC — completed 01 Dec');
    expect(screen.getByTestId('run-label-sess-review'))
      .toHaveTextContent('IAM hardening pass — human review 05 Dec');

    const labels = screen.getAllByTestId(/^run-label-/).map((node) => node.textContent ?? '');
    labels.forEach((label) => expect(label).not.toContain('/'));
  });

  it('asks the API for a plain page — no status/search params it would reject', async () => {
    respondWith();
    renderRuns();
    await screen.findByTestId('run-row-sess-new');

    const call = (workflowService.getPipelines as any).mock.calls.at(-1)[0] ?? {};
    expect(call.status).toBeUndefined();
    expect(call.searchQuery).toBeUndefined();
    expect(call.limit).toBe(20);
  });
});

describe('navigation', () => {
  it('opens the run detail route when a row is clicked', async () => {
    const user = userEvent.setup();
    respondWith();
    renderRuns();

    await user.click(await screen.findByTestId('run-row-sess-new'));
    await waitFor(() => expect(screen.getByTestId('probe-pathname')).toHaveTextContent('/pipelines/sess-new'));
  });

  it('is keyboard operable (Enter on a focused row)', async () => {
    const user = userEvent.setup();
    respondWith();
    renderRuns();

    const row = await screen.findByTestId('run-row-sess-review');
    expect(row).toHaveAttribute('tabindex', '0');
    row.focus();
    await user.keyboard('{Enter}');
    await waitFor(() => expect(screen.getByTestId('probe-pathname')).toHaveTextContent('/pipelines/sess-review'));
  });
});

describe('search / sort / filter', () => {
  it('filters rows by a client-side substring', async () => {
    const user = userEvent.setup();
    respondWith();
    renderRuns();

    await screen.findByTestId('run-row-sess-new');
    await user.type(screen.getByTestId('runs-search-input'), 'iam');

    expect(screen.getByTestId('run-row-sess-review')).toBeInTheDocument();
    expect(screen.queryByTestId('run-row-sess-new')).not.toBeInTheDocument();
  });

  it('re-orders by the sort control', async () => {
    const user = userEvent.setup();
    respondWith();
    renderRuns();
    await screen.findByTestId('run-row-sess-new');

    const rowOrder = () => within(screen.getByTestId('runs-table')).getAllByTestId(/^run-row-/).map((r) => r.getAttribute('data-testid'));
    expect(rowOrder()).toEqual(['run-row-sess-new', 'run-row-sess-review', 'run-row-sess-old']);

    await user.selectOptions(screen.getByTestId('runs-sort-select'), 'oldest');
    expect(rowOrder()).toEqual(['run-row-sess-old', 'run-row-sess-review', 'run-row-sess-new']);

    await user.selectOptions(screen.getByTestId('runs-sort-select'), 'name');
    expect(rowOrder()[0]).toBe('run-row-sess-review'); // "iam-hardening pass" sorts first
  });

  it('narrows to a status chip', async () => {
    const user = userEvent.setup();
    respondWith();
    renderRuns();
    await screen.findByTestId('run-row-sess-new');

    await user.click(screen.getByTestId('runs-status-chip-failed'));
    expect(screen.getByTestId('run-row-sess-new')).toBeInTheDocument();
    expect(screen.queryByTestId('run-row-sess-old')).not.toBeInTheDocument();
  });

  it('honours ?sort= and ?q= deep links from the dashboard tiles', async () => {
    respondWith();
    renderRuns('/pipelines?sort=oldest&q=iam');
    await screen.findByTestId('run-row-sess-review');
    expect(screen.queryByTestId('run-row-sess-new')).not.toBeInTheDocument();
  });
});

describe('retry honesty', () => {
  it('disables Retry with an explanation when no rerun endpoint exists', async () => {
    respondWith();
    renderRuns();

    const retry = await screen.findByTestId('run-retry-button-sess-new');
    expect(retry).toBeDisabled();
    expect(retry).toHaveAttribute('title', 'Requires backend rerun endpoint');
    expect(screen.getByTestId('runs-retry-limitation-note')).toBeInTheDocument();
  });

  it('activates Retry when the service does expose a rerun capability', async () => {
    const user = userEvent.setup();
    respondWith();
    (workflowService as any).rerunSession = vi.fn().mockResolvedValue({ ok: true });

    try {
      renderRuns();
      const retry = await screen.findByTestId('run-retry-button-sess-new');
      expect(retry).toBeEnabled();
      expect(screen.queryByTestId('runs-retry-limitation-note')).not.toBeInTheDocument();

      await user.click(retry);
      await waitFor(() => expect((workflowService as any).rerunSession).toHaveBeenCalledWith('sess-new'));
    } finally {
      delete (workflowService as any).rerunSession;
    }
  });
});
