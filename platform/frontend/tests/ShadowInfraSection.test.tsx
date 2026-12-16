// SPDX-License-Identifier: MPL-2.0
/**
 * kanban t_9c9d8175 — Shadow infrastructure section behaviour.
 *
 * The driftService is a hoisted double (no fetch, no network). Everything
 * asserted here is a BEHAVIOUR a user can observe:
 *
 *   1. history rows come from the `snapshots` envelope (NOT `items`);
 *   2. NULL counters render "\u2014" — "not yet measured" must never read as
 *      "measured zero";
 *   3. an empty workspace box refuses locally; the POST is never fired;
 *   4. a queued scan (202) toasts the minted snapshot id, admits the row
 *      arrives later, and refreshes the history on a delay;
 *   5. loading, error+Retry and empty are three different pictures.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import ShadowInfraSection from '../components/ShadowInfraSection';
import toast from 'react-hot-toast';

const drift = vi.hoisted(() => ({
  listShadowHistory: vi.fn(),
  triggerShadowScan: vi.fn(),
}));

vi.mock('../services/driftService', () => ({
  __esModule: true,
  driftService: {
    listShadowHistory: (...args: unknown[]) => drift.listShadowHistory(...args),
    triggerShadowScan: (...args: unknown[]) => drift.triggerShadowScan(...args),
  },
  default: { listShadowHistory: (...args: unknown[]) => drift.listShadowHistory(...args) },
}));

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

const SNAPSHOT = {
  id: 'snap-1',
  workspace_id: 'ws-alpha',
  project_id: null,
  scan_started_at: '2026-03-02T09:00:00+00:00',
  scan_finished_at: '2026-03-02T09:04:00+00:00',
  total_resources: 42,
  matched_resources: 40,
  shadow_resources: 2,
  status: 'completed',
  error_detail: null,
  created_at: '2026-03-02T09:00:00+00:00',
  updated_at: '2026-03-02T09:04:00+00:00',
};

/** A worker that has not reported yet: every counter is NULL. */
const PENDING = {
  ...SNAPSHOT,
  id: 'snap-pending',
  status: 'running',
  scan_finished_at: null,
  total_resources: null,
  matched_resources: null,
  shadow_resources: null,
};

beforeEach(() => {
  drift.listShadowHistory.mockReset();
  drift.triggerShadowScan.mockReset();
  vi.mocked(toast.success).mockClear();
  vi.mocked(toast.error).mockClear();
  drift.listShadowHistory.mockResolvedValue({ snapshots: [SNAPSHOT], total: 1 });
});

afterEach(() => {
  vi.useRealTimers();
});

describe('ShadowInfraSection', () => {
  it('renders history rows from the snapshots envelope', async () => {
    render(<ShadowInfraSection />);

    await waitFor(() => expect(screen.getByTestId('shadow-history-row-snap-1')).toBeInTheDocument());
    expect(screen.getByTestId('shadow-history-table')).toBeInTheDocument();
    expect(screen.getByTestId('shadow-caption')).toHaveTextContent('1 scan(s)');
  });

  it('renders NULL counters as em-dashes — never as zero', async () => {
    drift.listShadowHistory.mockResolvedValue({ snapshots: [PENDING], total: 1 });
    render(<ShadowInfraSection />);

    await waitFor(() =>
      expect(screen.getByTestId('shadow-history-row-snap-pending')).toBeInTheDocument(),
    );
    const row = screen.getByTestId('shadow-history-row-snap-pending');
    const cells = Array.from(row.querySelectorAll('td'));
    // Total / Matched / Shadow columns (indices 3..5) plus error detail (6).
    expect(cells[3].textContent).toBe('\u2014');
    expect(cells[4].textContent).toBe('\u2014');
    expect(cells[5].textContent).toBe('\u2014');
    expect(cells[6].textContent).toBe('\u2014');
    // and the counter columns never fabricate a zero
    expect([cells[3], cells[4], cells[5]].map((c) => c.textContent)).not.toContain('0');
  });

  it('refuses an empty workspace locally and never fires the POST', async () => {
    render(<ShadowInfraSection />);
    await waitFor(() => expect(screen.getByTestId('shadow-run-button')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('shadow-run-button'));

    expect(toast.error).toHaveBeenCalled();
    expect(drift.triggerShadowScan).not.toHaveBeenCalled();
  });

  it('queues the scan with only workspace_id, toasts the snapshot id, and refreshes late', async () => {
    vi.useFakeTimers();
    drift.triggerShadowScan.mockResolvedValue({
      queued: true,
      snapshot_id: 'snap-minted-abcdef',
      queue: 'shadow',
    });
    render(<ShadowInfraSection />);
    // Flush the initial history fetch under fake timers.
    await act(async () => {
      await Promise.resolve();
    });

    fireEvent.change(screen.getByTestId('shadow-workspace-input'), {
      target: { value: 'prod-network' },
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId('shadow-run-button'));
    });

    expect(drift.triggerShadowScan).toHaveBeenCalledWith({ workspace_id: 'prod-network' });
    expect(toast.success).toHaveBeenCalledWith(
      expect.stringContaining('snap-min'),
    );
    expect(toast.success).toHaveBeenCalledWith(expect.stringContaining('worker reports'));

    // The delayed refresh fires at +1500ms — not immediately, not fake-success.
    expect(drift.listShadowHistory).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });
    expect(drift.listShadowHistory).toHaveBeenCalledTimes(2);
  });

  it('shows an ERROR panel with Retry when the load fails — never an empty table', async () => {
    drift.listShadowHistory.mockRejectedValue(new Error('SHADOW_HISTORY_QUERY_FAILED'));
    render(<ShadowInfraSection />);

    await waitFor(() => expect(screen.getByTestId('shadow-error')).toBeInTheDocument());
    expect(screen.getByTestId('shadow-error')).toHaveTextContent('SHADOW_HISTORY_QUERY_FAILED');
    expect(screen.queryByTestId('shadow-empty')).not.toBeInTheDocument();

    drift.listShadowHistory.mockResolvedValue({ snapshots: [SNAPSHOT], total: 1 });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.getByTestId('shadow-history-row-snap-1')).toBeInTheDocument());
  });

  it('shows a distinct EMPTY picture when nothing has ever run', async () => {
    drift.listShadowHistory.mockResolvedValue({ snapshots: [], total: 0 });
    render(<ShadowInfraSection />);

    await waitFor(() => expect(screen.getByTestId('shadow-empty')).toBeInTheDocument());
    expect(screen.getByTestId('shadow-empty')).toHaveTextContent('No shadow scans recorded yet.');
    expect(screen.queryByTestId('shadow-error')).not.toBeInTheDocument();
  });

  it('shows the loading picture while the first fetch is in flight', () => {
    drift.listShadowHistory.mockReturnValue(new Promise(() => undefined));
    render(<ShadowInfraSection />);

    expect(screen.getByTestId('shadow-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('shadow-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('shadow-error')).not.toBeInTheDocument();
  });
});
