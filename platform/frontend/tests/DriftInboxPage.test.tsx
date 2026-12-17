// SPDX-License-Identifier: MPL-2.0
/**
 * F2.8 — Drift Inbox page behaviour.
 *
 * Services are hoisted doubles (no fetch, no network) and Monaco is mocked out
 * (it is a heavyweight editor with its own suite), so every assertion is about
 * BEHAVIOUR a user can observe:
 *
 *   1. filters reach the SERVER as query params (the backend implements them all —
 *      narrowing a downloaded page client-side would be a lie about paging);
 *   2. clicking a row opens the detail slide-over;
 *   3. acknowledging calls the service and PATCHES the row in place (the badge
 *      follows `effective_status`, not the stored status);
 *   4. "Propose AI fix" commissions a remediation proposal CITING the drift event;
 *   5. a failed load renders an ERROR panel, never an empty inbox.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

import DriftInboxPage from '../pages/DriftInboxPage';

const drift = vi.hoisted(() => ({
  listEvents: vi.fn(),
  getEvent: vi.fn(),
  ackEvent: vi.fn(),
  snoozeEvent: vi.fn(),
  resolveEvent: vi.fn(),
  triggerScan: vi.fn(),
}));

const remediation = vi.hoisted(() => ({ proposeRemediationForDrift: vi.fn() }));

vi.mock('../services/driftService', () => ({
  __esModule: true,
  // Named export the page imports for the Propose-AI-Fix CTA.
  proposeRemediationForDrift: (...args: unknown[]) => remediation.proposeRemediationForDrift(...args),
  driftService: {
    listEvents: (...args: unknown[]) => drift.listEvents(...args),
    getEvent: (...args: unknown[]) => drift.getEvent(...args),
    ackEvent: (...args: unknown[]) => drift.ackEvent(...args),
    snoozeEvent: (...args: unknown[]) => drift.snoozeEvent(...args),
    resolveEvent: (...args: unknown[]) => drift.resolveEvent(...args),
    triggerScan: (...args: unknown[]) => drift.triggerScan(...args),
  },
  default: { listEvents: (...args: unknown[]) => drift.listEvents(...args) },
}));

// Monaco is a real editor with its own tests; here it only has to EXIST.
vi.mock('../pipeline/MonacoDiffPreview', () => ({
  __esModule: true,
  default: () => <div data-testid="monaco-diff-stub" />,
}));

vi.mock('../components/DriftAlertChannelsPanel', () => ({
  __esModule: true,
  default: ({ onClose }: { onClose: () => void }) => (
    <div data-testid="channels-panel-stub">
      <button type="button" onClick={onClose}>
        close channels
      </button>
    </div>
  ),
}));

// T5 (kanban t_9c9d8175) — the three new embedded sections self-fetch via
// driftService; stubbing them here keeps THIS suite about the page's own
// behaviour (and avoids unmocked service calls leaking into assertions).
vi.mock('../components/MonitoringSchedulesPanel', () => ({
  __esModule: true,
  default: ({ onClose }: { onClose: () => void }) => (
    <div data-testid="monitoring-panel-stub">
      <button type="button" onClick={onClose}>
        close monitoring
      </button>
    </div>
  ),
}));

vi.mock('../components/ShadowInfraSection', () => ({
  __esModule: true,
  default: () => <div data-testid="shadow-infra-stub" />,
}));

// Captured so a test can assert the page still feeds the trends section the
// ACTIVE PROJECT (kanban t_e9c35496 regression guard).
const trends = vi.hoisted(() => ({ props: null as Record<string, unknown> | null }));

vi.mock('../components/DriftTrendsSection', () => ({
  __esModule: true,
  default: (props: Record<string, unknown>) => {
    trends.props = props;
    return <div data-testid="drift-trends-stub" />;
  },
}));

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

vi.mock('../store/useProjectStore', () => {
  const STATE = { currentProjectId: 'proj-alpha' };
  const useProjectStore = Object.assign(
    (selector: (state: typeof STATE) => unknown) => selector(STATE),
    { getState: () => STATE },
  );
  return { __esModule: true, useProjectStore };
});

vi.mock('../store/useAppStore', () => ({
  __esModule: true,
  useAppStore: (selector: (state: Record<string, unknown>) => unknown) =>
    selector({ hasProjectEditAccess: () => true, isAdmin: () => true }),
}));

const EVENT = {
  id: 'evt-1',
  workspace_id: 'ws-alpha',
  project_id: 'proj-alpha',
  source: 'tofu',
  scan_id: 'scan-1',
  resource_address: 'aws_instance.web',
  action: 'update',
  attribute_diff: [{ attribute: 'instance_type', before: 't3.small', after: 't3.medium' }],
  severity: 'high',
  status: 'open',
  effective_status: 'open',
  detected_at: '2026-03-01T12:00:00+00:00',
  created_at: '2026-03-01T12:00:00+00:00',
  updated_at: '2026-03-01T12:00:00+00:00',
  advisory_only: false,
};

const AGGREGATE = { ...EVENT, id: 'evt-agg', resource_address: null, attribute_diff: null };

const renderPage = (initialPath = '/drift-inbox') =>
  render(
    <MemoryRouter initialEntries={[initialPath]}>
      <DriftInboxPage />
    </MemoryRouter>,
  );

beforeEach(() => {
  drift.listEvents.mockReset();
  drift.getEvent.mockReset();
  drift.ackEvent.mockReset();
  drift.snoozeEvent.mockReset();
  drift.resolveEvent.mockReset();
  drift.triggerScan.mockReset();
  remediation.proposeRemediationForDrift.mockReset();
  drift.listEvents.mockResolvedValue({ items: [EVENT], total: 1 });
  drift.getEvent.mockResolvedValue(EVENT);
  drift.ackEvent.mockResolvedValue({ ...EVENT, effective_status: 'acknowledged' });
  remediation.proposeRemediationForDrift.mockResolvedValue(undefined);
  trends.props = null;
});

describe('DriftInboxPage', () => {
  it('issues a filtered fetch with the expected params', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-row-evt-1')).toBeInTheDocument());

    fireEvent.change(screen.getByTestId('drift-address-input'), {
      target: { value: 'aws_instance' },
    });
    fireEvent.click(screen.getByTestId('drift-severity-high'));
    fireEvent.click(screen.getByTestId('drift-status-open'));

    await waitFor(() =>
      expect(drift.listEvents).toHaveBeenCalledWith(
        expect.objectContaining({
          // The ACTIVE PROJECT scopes the query via `project_id`; the sandbox
          // box starts EMPTY (it is a name override, never a project UUID).
          project_id: 'proj-alpha',
          workspace_id: undefined,
          resource_address: 'aws_instance',
          severity: ['high'],
          status: ['open'],
        }),
      ),
    );
  });

  it('renders rows with the severity badge and the EFFECTIVE status', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-row-evt-1')).toBeInTheDocument());

    expect(screen.getByTestId('drift-row-severity-evt-1')).toHaveTextContent('high');
    expect(screen.getByTestId('drift-row-status-evt-1')).toHaveTextContent('open');
    expect(screen.getByTestId('drift-row-address-evt-1')).toHaveTextContent('aws_instance.web');
    expect(screen.getByTestId('drift-total-count')).toHaveTextContent('1 event(s)');
  });

  it('labours an unattributed event as an aggregate, not as a blank row', async () => {
    drift.listEvents.mockResolvedValue({ items: [AGGREGATE], total: 1 });
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-row-aggregate-evt-agg')).toBeInTheDocument());
    expect(screen.getByTestId('drift-row-aggregate-evt-agg')).toHaveTextContent('aggregate');
  });

  it('shows an ERROR panel when the load fails — never an empty inbox', async () => {
    drift.listEvents.mockRejectedValue(new Error('DRIFT_QUERY_FAILED'));
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-error-state')).toBeInTheDocument());
    expect(screen.getByTestId('drift-error-state')).toHaveTextContent('DRIFT_QUERY_FAILED');
    expect(screen.queryByTestId('drift-empty-state')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('drift-retry-button'));
    await waitFor(() => expect(drift.listEvents).toHaveBeenCalledTimes(2));
  });

  it('opens the detail slide-over when a row is clicked', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-row-evt-1')).toBeInTheDocument());
    expect(screen.queryByTestId('drift-detail-panel')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('drift-row-evt-1'));

    expect(screen.getByTestId('drift-detail-panel')).toBeInTheDocument();
    expect(screen.getByTestId('drift-detail-title')).toHaveTextContent('aws_instance.web');
    // MonacoDiffPreview is lazy-loaded (React.lazy) — wait for the Suspense resolve.
    await waitFor(() => expect(screen.getByTestId('monaco-diff-stub')).toBeInTheDocument());
  });

  it('acknowledging calls the service and patches the row state', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('drift-row-evt-1'));
    fireEvent.click(screen.getByTestId('drift-ack-button'));

    await waitFor(() => expect(drift.ackEvent).toHaveBeenCalledWith('evt-1'));
    await waitFor(() => expect(screen.getByTestId('drift-row-status-evt-1')).toHaveTextContent('acknowledged'));
  });

  it('snoozing honours the chosen preset window', async () => {
    drift.snoozeEvent.mockResolvedValue({ ...EVENT, effective_status: 'snoozed' });
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('drift-row-evt-1'));
    fireEvent.click(screen.getByTestId('drift-snooze-24'));

    await waitFor(() => expect(drift.snoozeEvent).toHaveBeenCalledWith('evt-1', 24));
  });

  it('Propose AI fix posts to /api/remediation/proposals citing the drift event', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('drift-row-evt-1'));
    fireEvent.click(screen.getByTestId('drift-propose-fix'));

    await waitFor(() =>
      expect(remediation.proposeRemediationForDrift).toHaveBeenCalledWith({
        project_id: 'proj-alpha',
        drift_event_id: 'evt-1',
        trigger: 'drift:aws_instance.web',
      }),
    );
    await waitFor(() => expect(screen.getByTestId('drift-propose-fix')).toHaveTextContent('Drafted'));
  });

  it('blocks the proposal CTA when the event has no project binding', async () => {
    drift.listEvents.mockResolvedValue({ items: [{ ...AGGREGATE, project_id: null }], total: 1 });
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-row-evt-agg')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('drift-row-evt-agg'));

    expect(screen.getByTestId('drift-propose-fix')).toBeDisabled();
    expect(screen.getByTestId('drift-propose-blocked')).toBeInTheDocument();
  });

  it('deep link ?event=<id> fetches and opens that event', async () => {
    renderPage('/drift-inbox?event=evt-1');

    await waitFor(() => expect(drift.getEvent).toHaveBeenCalledWith('evt-1'));
    await waitFor(() => expect(screen.getByTestId('drift-detail-panel')).toBeInTheDocument());
  });

  it('scopes the events query to the active project without any typed filter', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-row-evt-1')).toBeInTheDocument());

    await waitFor(() =>
      expect(drift.listEvents).toHaveBeenCalledWith(
        expect.objectContaining({ project_id: 'proj-alpha', workspace_id: undefined }),
      ),
    );
  });

  it('sends a typed sandbox name as workspace_id ALONGSIDE the active project_id', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-row-evt-1')).toBeInTheDocument());

    fireEvent.change(screen.getByTestId('drift-workspace-input'), {
      target: { value: '0335d2c1da49' },
    });

    // Backend ANDs both predicates: typing narrows WITHIN the active project.
    await waitFor(() =>
      expect(drift.listEvents).toHaveBeenCalledWith(
        expect.objectContaining({
          project_id: 'proj-alpha',
          workspace_id: '0335d2c1da49',
        }),
      ),
    );
  });

  it('feeds the trends section the active project id', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-trends-stub')).toBeInTheDocument());
    expect(trends.props).toMatchObject({ projectId: 'proj-alpha' });
  });

  it('"Run scan" queues a probe for the entered workspace', async () => {
    drift.triggerScan.mockResolvedValue({ enqueued: 1, queue: 'drift' });
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-run-scan')).toBeInTheDocument());
    // The sandbox box starts empty (a scan needs a SANDBOX NAME, not a project
    // UUID), so the operator must type one before the scan has a subject.
    fireEvent.change(screen.getByTestId('drift-workspace-input'), {
      target: { value: '0335d2c1da49' },
    });
    fireEvent.click(screen.getByTestId('drift-run-scan'));

    await waitFor(() =>
      expect(drift.triggerScan).toHaveBeenCalledWith({ workspace_id: '0335d2c1da49' }),
    );
  });

  it('opening the channels panel mounts the settings slide-over', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-alert-channels')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('drift-alert-channels'));

    expect(screen.getByTestId('channels-panel-stub')).toBeInTheDocument();
  });

  it('"Monitoring schedule" opens the schedules panel and closes again', async () => {
    renderPage();

    await waitFor(() =>
      expect(screen.getByTestId('drift-monitoring-schedule')).toBeInTheDocument(),
    );
    // The trends + shadow sections are mounted below the grid from the start.
    expect(screen.getByTestId('drift-trends-stub')).toBeInTheDocument();
    expect(screen.getByTestId('shadow-infra-stub')).toBeInTheDocument();
    expect(screen.queryByTestId('monitoring-panel-stub')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('drift-monitoring-schedule'));
    expect(screen.getByTestId('monitoring-panel-stub')).toBeInTheDocument();

    fireEvent.click(screen.getByText('close monitoring'));
    expect(screen.queryByTestId('monitoring-panel-stub')).not.toBeInTheDocument();
  });
});
