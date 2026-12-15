// SPDX-License-Identifier: MPL-2.0
/**
 * U1.12 — Usage Analytics tells the truth.
 *
 * Pinned here: the DEFAULT window is a rolling 30 days ending TODAY (the file
 * used to hard-code March 2026), an empty dataset produces GUIDANCE with doors
 * to the features that create data, a failing service produces an ERROR with a
 * Retry that really refetches, and changing the preset refetches.
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

import UsageAnalyticsPage, { PIE_PALETTE } from '../pages/UsageAnalyticsPage';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const readSource = (relativePath: string): string =>
  readFileSync(resolve(process.cwd(), relativePath), 'utf8');
import { useProjectStore } from '../store/useProjectStore';

vi.mock('react-hot-toast', () => ({
  default: Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() }),
}));

const fetchMock = vi.fn();

const jsonResponse = (body: unknown, init: ResponseInit = { status: 200 }) =>
  Promise.resolve({
    ok: init.status! >= 200 && init.status! < 300,
    status: init.status!,
    statusText: init.statusText ?? 'OK',
    json: () => Promise.resolve(body),
  } as Response);

/** Independent re-implementation of "last N days ending today" (local calendar). */
const expectedWindow = (days: number) => {
  const now = new Date();
  const end = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const start = new Date(end);
  start.setDate(start.getDate() - (days - 1));
  const fmt = (d: Date) =>
    `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  return { start: fmt(start), end: fmt(end) };
};

const calledUrl = (callIndex = 0): URL => {
  const raw = fetchMock.mock.calls[callIndex][0] as string;
  return new URL(raw, 'http://localhost');
};

const EMPTY_BODY = {
  success: true,
  result: {
    metrics: { totalGenerations: 0, totalDeployments: 0, successRate: 0 },
    cost: { currentMonthCost: 0, projectedEndOfMonthCost: 0, savingsVsLastMonth: 0 },
    generationsOverTime: [],
    deploymentsOverTime: [],
    modelPerformance: [],
    cloudProviderDistribution: [],
  },
};

const FILLED_BODY = {
  success: true,
  result: {
    metrics: { totalGenerations: 12, totalDeployments: 4, successRate: 92 },
    cost: { currentMonthCost: 41.5, projectedEndOfMonthCost: 88, savingsVsLastMonth: 7 },
    generationsOverTime: [
      { date: '2026-12-01T00:00:00Z', count: 3 },
      { date: '2026-12-02T00:00:00Z', count: 9 },
    ],
    deploymentsOverTime: [{ date: '2026-12-02T00:00:00Z', count: 4 }],
    modelPerformance: [{ modelName: 'claude-sonnet', provider: 'anthropic', successRate: 95 }],
    cloudProviderDistribution: [{ provider: 'aws', percentage: 100 }],
  },
};

const renderPage = () =>
  render(
    <MemoryRouter initialEntries={['/usage-analytics']}>
      <UsageAnalyticsPage />
    </MemoryRouter>,
  );

beforeEach(() => {
  vi.clearAllMocks();

  vi.stubGlobal('fetch', fetchMock);
  useProjectStore.setState({ currentProjectId: 'proj-1' });
});

describe('rolling date defaults', () => {
  it('asks for the 30 days ending today by default — no calendar literals', async () => {
    fetchMock.mockReturnValue(jsonResponse(FILLED_BODY));
    renderPage();

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const url = calledUrl(0);
    const { start, end } = expectedWindow(30);
    expect(url.searchParams.get('range')).toBe('30d');
    expect(url.searchParams.get('start')).toBe(start);
    expect(url.searchParams.get('end')).toBe(end);
    expect(url.searchParams.get('start')).not.toMatch(/2026-03/);
  });

  it('refetches when the preset changes', async () => {
    fetchMock.mockReturnValue(jsonResponse(FILLED_BODY));
    renderPage();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    await userEvent.selectOptions(screen.getByTestId('date-range-select'), '7d');

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    const url = calledUrl(1);
    expect(url.searchParams.get('range')).toBe('7d');
    expect(url.searchParams.get('start')).toBe(expectedWindow(7).start);
    expect(url.searchParams.get('end')).toBe(expectedWindow(7).end);
  });

  it('offers 7d / 30d / 90d presets plus a custom range', () => {
    fetchMock.mockReturnValue(jsonResponse(EMPTY_BODY));
    renderPage();
    const options = Array.from((screen.getByTestId('date-range-select') as HTMLSelectElement).options).map((o) => o.value);
    expect(options).toEqual(['7d', '30d', '90d', 'custom']);
  });
});

describe('empty versus broken', () => {
  it('guides the user towards the feature that creates data', async () => {
    fetchMock.mockReturnValue(jsonResponse(EMPTY_BODY));
    renderPage();

    const empty = await screen.findByTestId('analytics-empty-state');
    expect(empty).toHaveTextContent(/no usage data yet/i);

    const generatorLink = screen.getByTestId('analytics-empty-generator-link');
    const runsLink = screen.getByTestId('analytics-empty-runs-link');
    expect(generatorLink).toHaveAttribute('href', '/generator');
    expect(runsLink).toHaveAttribute('href', '/pipelines');

    // Blank axes are NOT rendered alongside the guidance.
    expect(screen.queryByTestId('bar-chart-container')).toBeNull();
    expect(screen.queryByTestId('line-chart-container')).toBeNull();
  });

  it('reports a service failure as an ERROR with a working Retry — not as empty', async () => {
    fetchMock.mockReturnValueOnce(jsonResponse({ message: 'boom' }, { status: 503, statusText: 'Service Unavailable' }));
    renderPage();

    const errorCard = await screen.findByTestId('analytics-error-state');
    expect(errorCard).toHaveTextContent(/usage analytics unavailable/i);
    expect(screen.queryByTestId('analytics-empty-state')).toBeNull();

    fetchMock.mockReturnValueOnce(jsonResponse(FILLED_BODY));
    await userEvent.click(within(errorCard).getByRole('button', { name: /retry/i }));

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByTestId('analytics-error-state')).toBeNull());
    expect(screen.getByTestId('line-chart-container')).toBeInTheDocument();
  });

  it('surfaces a network blow-up honestly too', async () => {
    fetchMock.mockReturnValue(Promise.reject(new Error('network down')));
    renderPage();
    expect(await screen.findByTestId('analytics-error-state')).toHaveTextContent(/network down/i);
  });

  it('charts real data when there is some', async () => {
    fetchMock.mockReturnValue(jsonResponse(FILLED_BODY));
    renderPage();
    await waitFor(() => expect(screen.getByTestId('line-chart-container')).toBeInTheDocument());
    expect(screen.getByTestId('bar-chart-container')).toBeInTheDocument();
    expect(screen.queryByTestId('analytics-empty-state')).toBeNull();
  });
});

describe('no fake forecast CTA (UX-R2)', () => {
  it('ships no "Detailed forecast" button — the forecast card carries real numbers only', async () => {
    fetchMock.mockReturnValue(jsonResponse(FILLED_BODY));
    renderPage();
    await waitFor(() => expect(screen.getByTestId('line-chart-container')).toBeInTheDocument());

    expect(screen.queryByRole('button', { name: /detailed forecast/i })).toBeNull();
    expect(screen.queryByText(/queued/i)).toBeNull();
    // The honest forecast CARD remains, showing the payload's projection.
    expect(screen.getByRole('heading', { name: /^forecast$/i })).toBeInTheDocument();
    expect(screen.getByText(/projected end of month spend/i)).toBeInTheDocument();
    expect(screen.getAllByText('$88.00').length).toBeGreaterThan(0);
  });
});

describe('UX-R8 — chart fills, axes, palette, skeletons', () => {
  it('renders shape-matched skeletons while loading — not plain text', async () => {
    fetchMock.mockReturnValue(new Promise(() => {})); // never resolves
    renderPage();

    const loading = screen.getByTestId('analytics-loading');
    expect(loading).toHaveAttribute('role', 'status');
    // Copy survives for assistive tech even though the visible text is gone.
    expect(within(loading).getByText(/loading usage analytics/i)).toBeInTheDocument();
    // 3 KPI frames (3 shapes each) + 2 chart frames (2 shapes each) = 13.
    expect(loading.querySelectorAll('.animate-shimmer').length).toBeGreaterThanOrEqual(5);
  });

  it('fills the line chart with a gradient area, draws the stroke in, and labels the last point', async () => {
    fetchMock.mockReturnValue(jsonResponse(FILLED_BODY));
    renderPage();

    const line = await screen.findByTestId('line-chart-container');
    expect(within(line).getByTestId('line-area-fill')).toBeInTheDocument();
    expect(within(line).getByTestId('line-stroke')).toHaveClass('chart-draw-line');
    // Last generationsOverTime entry in FILLED_BODY is count 9.
    expect(within(line).getByTestId('line-last-value')).toHaveTextContent('9');
  });

  it('gives the bar chart gridlines, min/max y labels and per-bar title tooltips', async () => {
    fetchMock.mockReturnValue(jsonResponse(FILLED_BODY));
    renderPage();

    const bars = await screen.findByTestId('bar-chart-container');
    expect(within(bars).getByTestId('bar-gridlines')).toBeInTheDocument();
    // maxValue over deploymentsOverTime is 4; floor is 0.
    expect(within(bars).getByText('4')).toBeInTheDocument();
    expect(within(bars).getByText('0')).toBeInTheDocument();
    expect(within(bars).getByTitle('4 deployments')).toBeInTheDocument();
  });

  it('paints pie slices from a >=6-hue palette instead of a hardcoded triple', async () => {
    expect(PIE_PALETTE.length).toBeGreaterThanOrEqual(6);
    expect(new Set(PIE_PALETTE).size).toBe(PIE_PALETTE.length);
    expect(PIE_PALETTE.every((hue) => /^#[0-9a-f]{6}$/.test(hue))).toBe(true);

    fetchMock.mockReturnValue(jsonResponse({
      ...FILLED_BODY,
      result: {
        ...FILLED_BODY.result,
        cloudProviderDistribution: [
          { provider: 'aws', percentage: 50 },
          { provider: 'gcp', percentage: 30 },
          { provider: 'azure', percentage: 20 },
        ],
      },
    }));
    renderPage();

    const pie = await screen.findByTestId('pie-chart-container');
    const fills = Array.from(pie.querySelectorAll('path')).map((path) => path.getAttribute('fill'));
    expect(fills).toHaveLength(3);
    expect(fills.every((fill) => PIE_PALETTE.includes(fill as (typeof PIE_PALETTE)[number]))).toBe(true);
    // Distinct hues per slice — the old triple would recycle color 1 onto slice 4+.
    expect(new Set(fills).size).toBe(3);
    expect(pie.querySelector('path')).toHaveClass('pie-slice');
  });

  it('keeps every new chart animation behind a prefers-reduced-motion guard', () => {
    const css = readSource('styles/tokens.css');
    expect(css).toContain('@keyframes chart-draw');
    expect(css).toContain('@keyframes pie-slice-in');
    const reducedBlock = css.slice(css.lastIndexOf('@media (prefers-reduced-motion: reduce)'));
    expect(reducedBlock).toContain('chart-draw');
    expect(reducedBlock).toContain('chart-fade-in');
    expect(reducedBlock).toContain('pie-slice-in');
  });
});
