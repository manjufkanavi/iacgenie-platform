// SPDX-License-Identifier: MPL-2.0
/**
 * kanban t_9c9d8175 — Drift trends section behaviour.
 *
 * The scans API is a hoisted double (no fetch). Asserted behaviours:
 *   1. scans bucket into per-day stacked bars by UTC day and classification,
 *      NULL classification landing in `other` ("unreported" — not invented);
 *   2. the projectId prop reaches the SERVER as a filter (client-side narrowing
 *      of a fetched page would be a lie about scope);
 *   3. the recent table caps at 25 rows and the caption ADMITS the truncation;
 *   4. error+Retry and empty are distinct pictures (never each other).
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import DriftTrendsSection from '../components/DriftTrendsSection';

const drift = vi.hoisted(() => ({ listScans: vi.fn() }));

vi.mock('../services/driftService', () => ({
  __esModule: true,
  driftService: { listScans: (...args: unknown[]) => drift.listScans(...args) },
  default: { listScans: (...args: unknown[]) => drift.listScans(...args) },
}));

const scan = (id: string, startedAt: string, classification: string | null): object => ({
  id,
  workspace_id: 'ws-alpha',
  project_id: 'p1',
  layer: 'layer_a',
  tool: 'opentofu',
  status: classification === null ? 'running' : 'completed',
  classification,
  exit_code: classification === null ? null : 0,
  started_at: startedAt,
  finished_at: classification === null ? null : startedAt,
});

const DAY1 = '2026-03-02';
const DAY2 = '2026-03-01';

beforeEach(() => {
  drift.listScans.mockReset();
  drift.listScans.mockResolvedValue({ items: [], total: 0 });
});

describe('DriftTrendsSection', () => {
  it('buckets scans into per-day stacked bars incl. NULL -> other', async () => {
    drift.listScans.mockResolvedValue({
      items: [
        scan('s1', `${DAY1}T10:00:00Z`, 'in_sync'),
        scan('s2', `${DAY1}T11:00:00Z`, 'drift_detected'),
        scan('s3', `${DAY1}T12:00:00Z`, 'failed'),
        scan('s4', `${DAY2}T10:00:00Z`, null),
      ],
      total: 4,
    });
    render(<DriftTrendsSection projectId="p1" />);

    const day1Bar = await waitFor(() =>
      screen.getByTestId(`trends-bar-${DAY1}`),
    );
    expect(screen.getByTestId(`trends-bar-${DAY2}`)).toBeInTheDocument();
    // Per-day counts rendered honestly ("N scans").
    expect(day1Bar).toHaveTextContent('3 scans');
    expect(screen.getByTestId(`trends-bar-${DAY2}`)).toHaveTextContent('1 scan');
    // Classification segments exist for each bucket present in the data.
    expect(screen.getByTestId(`trends-segment-${DAY1}-in_sync`)).toBeInTheDocument();
    expect(screen.getByTestId(`trends-segment-${DAY1}-drift_detected`)).toBeInTheDocument();
    expect(screen.getByTestId(`trends-segment-${DAY1}-failed`)).toBeInTheDocument();
    // NULL classification lands in `other` — never dropped, never guessed.
    expect(screen.getByTestId(`trends-segment-${DAY2}-other`)).toBeInTheDocument();
    // Legend vocabulary present.
    expect(screen.getByTestId('trends-legend-in_sync')).toBeInTheDocument();
    expect(screen.getByTestId('trends-legend-other')).toBeInTheDocument();
  });

  it('sends the projectId prop to the server as a filter', async () => {
    render(<DriftTrendsSection projectId="p1" />);

    await waitFor(() => expect(drift.listScans).toHaveBeenCalled());
    expect(drift.listScans).toHaveBeenCalledWith({ project_id: 'p1', limit: 200 });
  });

  it('caps the recent table at 25 rows and admits the truncation in the caption', async () => {
    const many = Array.from({ length: 40 }, (_unused, index) =>
      scan(`scan-${index}`, `${DAY1}T${String(index).padStart(2, '0')}:00:00Z`, 'in_sync'),
    );
    drift.listScans.mockResolvedValue({ items: many, total: 137 });
    render(<DriftTrendsSection projectId="p1" />);

    await waitFor(() => expect(screen.getByTestId('trends-row-scan-0')).toBeInTheDocument());
    expect(screen.getByTestId('trends-row-scan-24')).toBeInTheDocument();
    expect(screen.queryByTestId('trends-row-scan-25')).not.toBeInTheDocument();
    expect(screen.getByTestId('trends-caption')).toHaveTextContent(
      'Showing 25 of 137 scans in the fetched window (limit 200).',
    );
  });

  it('shows an ERROR panel with Retry — never the empty state', async () => {
    drift.listScans.mockRejectedValue(new Error('SCAN_HISTORY_QUERY_FAILED'));
    render(<DriftTrendsSection projectId="p1" />);

    await waitFor(() => expect(screen.getByTestId('trends-error')).toBeInTheDocument());
    expect(screen.getByTestId('trends-error')).toHaveTextContent('SCAN_HISTORY_QUERY_FAILED');
    expect(screen.queryByTestId('trends-empty')).not.toBeInTheDocument();

    drift.listScans.mockResolvedValue({
      items: [scan('s9', `${DAY1}T10:00:00Z`, 'in_sync')],
      total: 1,
    });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.getByTestId('trends-row-s9')).toBeInTheDocument());
  });

  it('shows a distinct EMPTY picture when no scans exist for the scope', async () => {
    render(<DriftTrendsSection projectId="p1" />);

    await waitFor(() => expect(screen.getByTestId('trends-empty')).toBeInTheDocument());
    expect(screen.getByTestId('trends-empty')).toHaveTextContent(
      'No drift scans recorded for this scope yet.',
    );
    expect(screen.queryByTestId('trends-error')).not.toBeInTheDocument();
  });

  it('shows the loading picture while the first fetch is in flight', () => {
    drift.listScans.mockReturnValue(new Promise(() => undefined));
    render(<DriftTrendsSection projectId="p1" />);

    expect(screen.getByTestId('trends-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('trends-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('trends-error')).not.toBeInTheDocument();
  });
});
