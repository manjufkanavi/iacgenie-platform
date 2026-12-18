// SPDX-License-Identifier: MPL-2.0
/**
 * Kanban t_bfafae89 — CM Drift Inbox component tests.
 *
 * The driftService module is a hoisted double (no fetch, no network), mirroring
 * SandboxPanel.test.tsx. Assertions cover the honesty contract end-to-end:
 * route-param project resolution, advisory-vs-proven card separation, host
 * derivation, filter wiring (single-value source, multi severity, ISO dates),
 * the sparkline's truncation caption, pagination bounds, scan history with an
 * honest running-scan row, error surfacing, and effective_status precedence.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import DriftInbox from '../pages/DriftInbox';
import type { DriftEvent, DriftScanRecord } from '../services/driftService';

const PROJECT_ID = 'proj-drift-1';

const drift = vi.hoisted(() => ({ listEvents: vi.fn(), listScans: vi.fn() }));

vi.mock('../services/driftService', () => ({
  __esModule: true,
  driftService: {
    listEvents: (...args: unknown[]) => drift.listEvents(...args),
    listScans: (...args: unknown[]) => drift.listScans(...args),
  },
  default: {
    listEvents: (...args: unknown[]) => drift.listEvents(...args),
    listScans: (...args: unknown[]) => drift.listScans(...args),
  },
}));

type Filters = {
  project_id?: string;
  source?: string;
  severity?: string[];
  since?: string;
  until?: string;
  limit?: number;
  offset?: number;
};

const daysAgoIso = (daysAgo: number): string =>
  new Date(Date.now() - daysAgo * 86400000).toISOString();

const makeEvent = (overrides: Partial<DriftEvent> = {}): DriftEvent => ({
  id: 'evt-1',
  workspace_id: 'ws-1',
  project_id: PROJECT_ID,
  source: 'ansible',
  scan_id: 'scan-1',
  resource_address: 'host:web01',
  action: 'modify',
  attribute_diff: [
    { attribute: 'sshd_config PermitRootLogin', before: 'prohibit-password', after: 'yes' },
  ],
  severity: 'high',
  status: 'open',
  effective_status: 'open',
  detected_at: daysAgoIso(0),
  created_at: daysAgoIso(0),
  updated_at: daysAgoIso(0),
  acknowledged_by: null,
  acknowledged_at: null,
  snoozed_until: null,
  resolved_by: null,
  resolved_at: null,
  resolution_note: null,
  advisory_only: false,
  ...overrides,
});

const makeScan = (overrides: Partial<DriftScanRecord> = {}): DriftScanRecord => {
  const startedAt = new Date(Date.now() - 5 * 60000);
  return {
    id: 'scan-done-1',
    workspace_id: 'ws-1',
    project_id: PROJECT_ID,
    layer: 'B',
    tool: 'ansible',
    status: 'completed',
    classification: 'drift_detected',
    exit_code: 1,
    started_at: startedAt.toISOString(),
    finished_at: new Date(startedAt.getTime() + 3 * 60000 + 12000).toISOString(),
    ...overrides,
  };
};

const renderInbox = () =>
  render(
    <MemoryRouter initialEntries={[`/projects/${PROJECT_ID}/drift`]}>
      <Routes>
        <Route path="/projects/:id/drift" element={<DriftInbox />} />
      </Routes>
    </MemoryRouter>,
  );

/** Convenience: the filters object of the FIRST listEvents call. */
const firstCallFilters = (): Filters => {
  const calls = drift.listEvents.mock.calls as unknown as Array<[Filters]>;
  if (calls.length === 0) throw new Error('no listEvents calls yet');
  return calls[0][0];
};

describe('DriftInbox', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    drift.listEvents.mockResolvedValue({ items: [], total: 0 });
    drift.listScans.mockResolvedValue({ items: [], total: 0 });
  });

  it('mounts with the route param project id and renders one card per event', async () => {
    drift.listEvents.mockResolvedValue({
      items: [makeEvent({ id: 'e1' }), makeEvent({ id: 'e2' })],
      total: 2,
    });
    renderInbox();
    await waitFor(() => expect(screen.getAllByTestId('event-card')).toHaveLength(2));
    // The FIRST call is the paginated list fetch, scoped by the route param.
    expect(firstCallFilters().project_id).toBe(PROJECT_ID);
  });

  it('fires listEvents with project_id from the route param', async () => {
    renderInbox();
    await waitFor(() => expect(drift.listEvents).toHaveBeenCalled());
    expect(firstCallFilters().project_id).toBe(PROJECT_ID);
  });

  it('renders the severity badge for an event', async () => {
    drift.listEvents.mockResolvedValue({ items: [makeEvent({ severity: 'high' })], total: 1 });
    renderInbox();
    await waitFor(() => screen.getByTestId('severity-badge'));
    expect(screen.getByTestId('severity-badge').textContent?.toLowerCase()).toContain('high');
  });

  it('separates advisory from proven cards', async () => {
    drift.listEvents.mockResolvedValue({
      items: [makeEvent({ id: 'proven' }), makeEvent({ id: 'advisory', advisory_only: true })],
      total: 2,
    });
    renderInbox();
    await waitFor(() => expect(screen.getAllByTestId('event-card')).toHaveLength(2));
    const cards = screen.getAllByTestId('event-card');
    const proven = cards.find((c) => c.getAttribute('data-event-id') === 'proven')!;
    const advisory = cards.find((c) => c.getAttribute('data-event-id') === 'advisory')!;
    expect(advisory.className).toContain('border-dashed');
    expect(within(advisory).getByTestId('advisory-tag').textContent).toContain('ADVISORY');
    expect(proven.className).not.toContain('border-dashed');
    expect(proven.textContent).not.toContain('ADVISORY');
  });

  it('derives the host from a host:-prefixed address and em-dashes otherwise', async () => {
    drift.listEvents.mockResolvedValue({
      items: [
        makeEvent({ id: 'h1', resource_address: 'host:web01' }),
        makeEvent({ id: 'h2', resource_address: 'sshd_config' }),
      ],
      total: 2,
    });
    renderInbox();
    await waitFor(() => expect(screen.getAllByTestId('event-host')).toHaveLength(2));
    const hosts = screen.getAllByTestId('event-host');
    expect(hosts[0].textContent).toContain('web01');
    expect(hosts[1].textContent?.trim()).toBe('\u2014');
  });

  it('labels a NULL resource_address as an unattributed aggregate event', async () => {
    drift.listEvents.mockResolvedValue({
      items: [makeEvent({ resource_address: null })],
      total: 1,
    });
    renderInbox();
    await waitFor(() => screen.getByTestId('event-card'));
    expect(screen.getByTestId('event-card').textContent).toContain('unattributed');
  });

  it('sends the tool filter as the single-value source param', async () => {
    renderInbox();
    await waitFor(() => expect(drift.listEvents).toHaveBeenCalled());
    fireEvent.change(screen.getByTestId('drift-tool-filter'), { target: { value: 'ansible' } });
    await waitFor(() => {
      const calls = drift.listEvents.mock.calls as unknown as Array<[Filters]>;
      expect(calls.some(([f]) => f.source === 'ansible')).toBe(true);
    });
  });

  it('omits the source param when the tool filter is All tools', async () => {
    renderInbox();
    await waitFor(() => expect(drift.listEvents).toHaveBeenCalled());
    expect(firstCallFilters().source).toBeUndefined();
  });

  it('toggles a severity chip into the severity array filter', async () => {
    renderInbox();
    await waitFor(() => expect(drift.listEvents).toHaveBeenCalled());
    fireEvent.click(screen.getByTestId('severity-chip-high'));
    await waitFor(() => {
      const calls = drift.listEvents.mock.calls as unknown as Array<[Filters]>;
      const withSeverity = calls.find(([f]) => Array.isArray(f.severity) && f.severity.includes('high'));
      expect(withSeverity).toBeTruthy();
    });
  });

  it('converts the since date to an ISO instant at UTC midnight', async () => {
    renderInbox();
    await waitFor(() => expect(drift.listEvents).toHaveBeenCalled());
    fireEvent.change(screen.getByTestId('drift-since'), { target: { value: '2026-12-01' } });
    await waitFor(() => {
      const calls = drift.listEvents.mock.calls as unknown as Array<[Filters]>;
      expect(calls.some(([f]) => typeof f.since === 'string' && f.since.endsWith('T00:00:00Z'))).toBe(true);
    });
  });

  it('renders sparkline bars bucketed by UTC day and captions server-side truncation', async () => {
    drift.listEvents.mockResolvedValue({
      items: [
        makeEvent({ id: 's1', detected_at: daysAgoIso(0) }),
        makeEvent({ id: 's2', detected_at: daysAgoIso(0) }),
        makeEvent({ id: 's3', detected_at: daysAgoIso(1) }),
        makeEvent({ id: 's4', detected_at: daysAgoIso(3) }),
      ],
      total: 500,
    });
    const { container } = renderInbox();
    await waitFor(() => expect(screen.getAllByTestId('spark-bar').length).toBeGreaterThan(0));
    expect(screen.getAllByTestId('spark-bar')).toHaveLength(30);
    const today = daysAgoIso(0).slice(0, 10);
    const heavyBar = container.querySelector(`[data-testid="spark-bar"][data-day="${today}"]`);
    expect(heavyBar?.getAttribute('data-count')).toBe('2');
    expect(screen.getByText(/older days may be undercounted/)).toBeInTheDocument();
  });

  it('paginates: shows the range, disables Prev on page one, Next advances the offset', async () => {
    drift.listEvents.mockResolvedValue({
      items: Array.from({ length: 25 }, (_, i) => makeEvent({ id: `e${i}` })),
      total: 60,
    });
    renderInbox();
    await waitFor(() => expect(screen.getByTestId('drift-pagination')).toBeInTheDocument());
    expect(screen.getByText('Showing 1\u201325 of 60')).toBeInTheDocument();
    expect(screen.getByTestId('pagination-prev')).toBeDisabled();
    fireEvent.click(screen.getByTestId('pagination-next'));
    await waitFor(() => {
      const calls = drift.listEvents.mock.calls as unknown as Array<[Filters]>;
      expect(calls.some(([f]) => f.offset === 25)).toBe(true);
    });
  });

  it('renders scan history with report expansion and honest running-scan placeholders', async () => {
    const done = makeScan();
    const running = makeScan({
      id: 'scan-running-1',
      status: 'running',
      classification: null,
      exit_code: null,
      finished_at: null,
    });
    drift.listScans.mockResolvedValue({ items: [done, running], total: 2 });
    renderInbox();
    await waitFor(() => screen.getByTestId(`view-report-${done.id}`));
    const doneRow = screen.getByTestId(`view-report-${done.id}`).closest('div')!
      .parentElement as HTMLElement;
    expect(doneRow.textContent).toContain('ansible');
    expect(doneRow.textContent).toContain('Drift detected');
    expect(screen.queryByTestId(`scan-report-${done.id}`)).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId(`view-report-${done.id}`));
    const report = screen.getByTestId(`scan-report-${done.id}`);
    expect(report.textContent).toContain(done.id);
    // The running scan: placeholders, never a fabricated "0s".
    const runningRow = screen.getByTestId(`view-report-${running.id}`).closest('div')!
      .parentElement as HTMLElement;
    expect(runningRow.textContent).toContain('\u2014');
    expect(runningRow.textContent).not.toContain('0s');
  });

  it('surfaces a thrown listEvents error and retries via Try again', async () => {
    let firstListCall = true;
    drift.listEvents.mockImplementation((filters?: Filters) => {
      // Only the PAGINATED list call fails once; the sparkline call (no offset)
      // keeps succeeding so the failure is unambiguous.
      if (filters && filters.offset !== undefined && firstListCall) {
        firstListCall = false;
        return Promise.reject(new Error('boom'));
      }
      return Promise.resolve({ items: [], total: 0 });
    });
    renderInbox();
    await waitFor(() => screen.getByText(/boom/));
    fireEvent.click(screen.getByRole('button', { name: /try again/i }));
    await waitFor(() => expect(drift.listEvents.mock.calls.length).toBeGreaterThanOrEqual(3));
    await waitFor(() => screen.getByText(/No CM drift recorded/));
  });

  it('distinguishes the no-filters empty state from the filtered-empty state', async () => {
    renderInbox();
    await waitFor(() => expect(screen.getByText(/No CM drift recorded/)).toBeInTheDocument());
    fireEvent.change(screen.getByTestId('drift-tool-filter'), { target: { value: 'ansible' } });
    await waitFor(() =>
      expect(screen.getByText(/No events match the current filters/)).toBeInTheDocument(),
    );
  });

  it('badges effective_status, not the stored status', async () => {
    drift.listEvents.mockResolvedValue({
      items: [makeEvent({ status: 'snoozed', effective_status: 'open' })],
      total: 1,
    });
    renderInbox();
    await waitFor(() => screen.getByTestId('event-effective-status'));
    expect(screen.getByTestId('event-effective-status').textContent?.trim()).toBe('open');
  });
});


// ---------------------------------------------------------------------------
// Card P4.2 - unified inbox: grouped lanes + infra-caused annotation
// ---------------------------------------------------------------------------

const makeAnnotation = (overrides: Partial<NonNullable<DriftEvent['causal_annotation']>> = {}) => ({
  kind: 'infra_caused_config_drift',
  label: 'Config drift caused by infra drift',
  target_ref: 'aws_instance.web',
  infra_event_id: 'infra-1',
  infra_resource_address: 'aws_instance.web[0]',
  infra_detected_at: daysAgoIso(0),
  window_hours: 24,
  ...overrides,
});

describe('DriftInbox grouped view (P4.2)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    drift.listScans.mockResolvedValue({ items: [], total: 0 });
  });

  /** One correlated pair + one ungrouped legacy tofu event. */
  const groupedPayload = () => {
    const cfg = makeEvent({
      id: 'cfg-1',
      source: 'ansible',
      component_id: 'webcfg',
      target_refs: { 'aws_instance.web': ['web-1'] },
      causal_annotation: makeAnnotation(),
    });
    const infra = makeEvent({
      id: 'infra-1',
      source: 'tofu',
      resource_address: 'aws_instance.web[0]',
    });
    const lonely = makeEvent({
      id: 'lonely-1',
      source: 'tofu',
      resource_address: 'aws_s3_bucket.logs',
    });
    return {
      items: [cfg, infra, lonely],
      total: 3,
      groups: [
        {
          component_id: 'webcfg',
          project_id: PROJECT_ID,
          event_count: 2,
          infra_events: [infra],
          config_events: [cfg],
        },
      ],
      ungrouped_event_ids: ['lonely-1'],
    };
  };

  it('renders grouped lanes with the component header and no double-render in the flat area', async () => {
    drift.listEvents.mockResolvedValue(groupedPayload());
    renderInbox();
    await waitFor(() => expect(screen.getByTestId('component-group')).toBeInTheDocument());

    const group = screen.getByTestId('component-group');
    expect(group.getAttribute('data-component-id')).toBe('webcfg');
    expect(within(screen.getByTestId('component-group-header')).getByText('webcfg')).toBeInTheDocument();
    expect(screen.getByTestId('component-group-count').textContent).toContain('2');
    // Infra lane holds the tofu card, config lane the CM card.
    expect(within(screen.getByTestId('infra-lane')).getByTestId('event-card').getAttribute('data-event-id')).toBe('infra-1');
    expect(within(screen.getByTestId('config-lane')).getByTestId('event-card').getAttribute('data-event-id')).toBe('cfg-1');
    // Exactly 3 cards total: grouped events are NOT re-rendered flat.
    expect(screen.getAllByTestId('event-card')).toHaveLength(3);
    // The ungrouped legacy card renders AFTER the groups, items order intact.
    const cards = screen.getAllByTestId('event-card');
    expect(cards[cards.length - 1].getAttribute('data-event-id')).toBe('lonely-1');
  });

  it('renders the INFRA-CAUSED badge + detail line on annotated cards only', async () => {
    drift.listEvents.mockResolvedValue(groupedPayload());
    renderInbox();
    await waitFor(() => expect(screen.getByTestId('causal-annotation')).toBeInTheDocument());

    expect(screen.getByTestId('causal-annotation').textContent).toContain('INFRA-CAUSED');
    const detail = screen.getByTestId('causal-annotation-detail');
    expect(detail.textContent).toContain('Config drift caused by infra drift');
    expect(detail.textContent).toContain('aws_instance.web[0]');
    expect(detail.textContent).toContain('within 24h');
    // Only the annotated card carries it (infra + lonely cards do not).
    expect(screen.getAllByTestId('causal-annotation')).toHaveLength(1);
  });

  it('legacy {items,total} payloads render through the untouched flat path', async () => {
    // Characterization of the zero-diff legacy path: ZERO component-group
    // testids, flat cards in items order.
    drift.listEvents.mockResolvedValue({
      items: [makeEvent({ id: 'l1' }), makeEvent({ id: 'l2' })],
      total: 2,
    });
    renderInbox();
    await waitFor(() => expect(screen.getAllByTestId('event-card')).toHaveLength(2));

    expect(screen.queryAllByTestId('component-group')).toHaveLength(0);
    expect(screen.queryAllByTestId('causal-annotation')).toHaveLength(0);
    const cards = screen.getAllByTestId('event-card');
    expect(cards[0].getAttribute('data-event-id')).toBe('l1');
    expect(cards[1].getAttribute('data-event-id')).toBe('l2');
  });

  it('shows an honest placeholder for an empty infrastructure lane', async () => {
    const payload = groupedPayload();
    payload.groups[0].infra_events = [];
    payload.groups[0].event_count = 1;
    drift.listEvents.mockResolvedValue(payload);
    renderInbox();
    await waitFor(() => expect(screen.getByTestId('infra-lane')).toBeInTheDocument());

    const placeholder = within(screen.getByTestId('infra-lane')).getByTestId('lane-empty');
    expect(placeholder.textContent).toContain('No infrastructure events on this page.');
    // The config lane still renders its card - never silence.
    expect(within(screen.getByTestId('config-lane')).getByTestId('event-card')).toBeInTheDocument();
  });

  it('keeps the pagination footer driven by page.total even with groups present', async () => {
    const payload = groupedPayload();
    payload.total = 60;
    drift.listEvents.mockResolvedValue(payload);
    renderInbox();
    await waitFor(() => expect(screen.getByTestId('drift-pagination')).toBeInTheDocument());

    expect(screen.getByText('Showing 1\u201325 of 60')).toBeInTheDocument();
    expect(screen.getByTestId('pagination-next')).toBeEnabled();
  });
});
