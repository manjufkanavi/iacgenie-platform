// SPDX-License-Identifier: MPL-2.0
/**
 * T6 — Drift Workspace page behaviour.
 *
 * Services are hoisted doubles (no fetch, no network) and Monaco is mocked out
 * (a heavyweight editor with its own suite), so every assertion is about
 * BEHAVIOUR a user can observe:
 *
 *   1. the default `needs-me` stage shows OPEN events plus drafted/gated
 *      proposals, sorted severity×age with orphan proposals trailing;
 *   2. event rows carry an attached-proposal chip with gates + approval wording;
 *   3. deep links (?event=<id>, ?proposal=<id>) fetch-by-id and open the detail;
 *   4. stages re-query the server and sync `?stage=`; row clicks open detail
 *      IN PLACE — never navigation;
 *   5. a failed load renders the ERROR panel, never an empty list; filters
 *      re-query the SERVER with params;
 *   6. the posture strip reads the SERVER summary (clickable segments,
 *      counters) and degrades independently of the list.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import toast from 'react-hot-toast';

import DriftWorkspacePage, { PROPOSAL_POLL_INTERVAL_MS } from '../pages/DriftWorkspacePage';
import type { RemediationProposal } from '../services/remediationService';

const drift = vi.hoisted(() => ({
  listEvents: vi.fn(),
  getSummary: vi.fn(),
  getEvent: vi.fn(),
  ackEvent: vi.fn(),
  snoozeEvent: vi.fn(),
  resolveEvent: vi.fn(),
  acceptEvent: vi.fn(),
  triggerScan: vi.fn(),
  listWorkspaces: vi.fn(),
}));

const remediation = vi.hoisted(() => ({ proposeRemediationForDrift: vi.fn() }));

vi.mock('../services/driftService', () => ({
  __esModule: true,
  // Named export the page imports for the Propose-AI-Fix CTA.
  proposeRemediationForDrift: (...args: unknown[]) => remediation.proposeRemediationForDrift(...args),
  driftService: {
    listEvents: (...args: unknown[]) => drift.listEvents(...args),
    getSummary: (...args: unknown[]) => drift.getSummary(...args),
    getEvent: (...args: unknown[]) => drift.getEvent(...args),
    ackEvent: (...args: unknown[]) => drift.ackEvent(...args),
    snoozeEvent: (...args: unknown[]) => drift.snoozeEvent(...args),
    resolveEvent: (...args: unknown[]) => drift.resolveEvent(...args),
    acceptEvent: (...args: unknown[]) => drift.acceptEvent(...args),
    triggerScan: (...args: unknown[]) => drift.triggerScan(...args),
    listWorkspaces: (...args: unknown[]) => drift.listWorkspaces(...args),
  },
  default: { listEvents: (...args: unknown[]) => drift.listEvents(...args) },
}));

const svc = vi.hoisted(() => ({
  listProposals: vi.fn(),
  getProposal: vi.fn(),
  getProposalTimeline: vi.fn(),
  approveProposal: vi.fn(),
  rejectProposal: vi.fn(),
  rollbackProposal: vi.fn(),
  retryApply: vi.fn(),
}));

vi.mock('../services/remediationService', () => ({
  __esModule: true,
  listProposals: (...args: unknown[]) => svc.listProposals(...args),
  getProposal: (...args: unknown[]) => svc.getProposal(...args),
  getProposalTimeline: (...args: unknown[]) => svc.getProposalTimeline(...args),
  approveProposal: (...args: unknown[]) => svc.approveProposal(...args),
  rejectProposal: (...args: unknown[]) => svc.rejectProposal(...args),
  rollbackProposal: (...args: unknown[]) => svc.rollbackProposal(...args),
  retryApply: (...args: unknown[]) => svc.retryApply(...args),
}));

// Monaco is a real editor with its own tests; here it only has to EXIST.
vi.mock('../pipeline/MonacoDiffPreview', () => ({
  __esModule: true,
  default: () => <div data-testid="monaco-diff-stub" />,
}));

const channels = vi.hoisted(() => ({ props: null as Record<string, unknown> | null }));

vi.mock('../components/DriftAlertChannelsPanel', () => ({
  __esModule: true,
  default: (props: Record<string, unknown>) => {
    channels.props = props;
    return (
      <div data-testid="channels-panel-stub">
        <button type="button" onClick={() => (props.onClose as () => void)()}>
          close channels
        </button>
      </div>
    );
  },
}));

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

// The toast must be CALLABLE (poll-timeout notice) and carry success/error.
vi.mock('react-hot-toast', () => {
  const fn = Object.assign((message: string) => message, {
    success: vi.fn(),
    error: vi.fn(),
  });
  return { __esModule: true, default: fn };
});

vi.mock('../store/useProjectStore', () => {
  const STATE = { currentProjectId: 'proj-alpha' };
  const useProjectStore = Object.assign(
    (selector: (state: typeof STATE) => unknown) => selector(STATE),
    { getState: () => STATE },
  );
  return { __esModule: true, useProjectStore };
});

// MERGE of both source suites' shapes — the page reads role (card wiring) AND
// edit-access (the triage panel's CTA gate).
vi.mock('../store/useAppStore', () => ({
  __esModule: true,
  useAppStore: (selector: (state: Record<string, unknown>) => unknown) =>
    selector({
      user: { roles: { global: 'admin', projects: {} } },
      hasProjectEditAccess: () => true,
    }),
}));

// The abilities probe hits the network in production; the card owns that suite.
vi.mock('../hooks/useAbilities', () => ({
  __esModule: true,
  useAbilities: () => ({
    can: () => true,
    isDestructive: () => false,
    role: 'admin',
    source: 'server',
    overrides: [],
    loading: false,
    error: null,
    refresh: async () => undefined,
  }),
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

const EVENT_CRITICAL = {
  ...EVENT,
  id: 'evt-c',
  severity: 'critical',
  detected_at: '2026-03-02T12:00:00+00:00',
};

const AGGREGATE = { ...EVENT, id: 'evt-agg', resource_address: null, attribute_diff: null };

const ALL_GATES = (['g1', 'g2', 'g3', 'g4', 'critique'] as const).map((gate) => ({
  gate,
  verdict: 'pass' as const,
  reasons: [],
  ran_at: '2026-03-01T11:00:00+00:00',
}));

const PROPOSAL: RemediationProposal = {
  id: 'prop-42',
  project_id: 'proj-alpha',
  drift_event_id: 'evt-1',
  status: 'drafted',
  title: 'Converge SG ingress to code',
  summary: 'Restores tagged SSH ingress from the repo definition.',
  diff_files: [],
  impacted_resources: [],
  gates: [...ALL_GATES],
  blast_radius: null,
  rollback_plan: null,
  change_windows: null,
  emergency_roles: ['owner'],
  created_by_agent: 'remediation-agent',
  created_at: '2026-03-01T12:00:00+00:00',
  approved_by: null,
  approved_at: null,
  window_ok: null,
};

const ORPHAN: RemediationProposal = { ...PROPOSAL, id: 'prop-orphan', drift_event_id: null };

const APPROVED: RemediationProposal = {
  ...PROPOSAL,
  id: 'prop-approved',
  status: 'approved',
  drift_event_id: null,
};

const DANGEROUS: RemediationProposal = {
  ...PROPOSAL,
  id: 'prop-danger',
  blast_radius: {
    resources_added: 0,
    resources_changed: 1,
    resources_destroyed: 2,
    environments: ['prod', 'staging'],
    estimated_cost_delta_usd: 9.99,
    notes: [],
  },
};

// T11 — the AC's mocked summary: critical:2 of total:57, while the loaded page
// holds ZERO critical rows — widths must come from the SERVER, not the page.
const SUMMARY = {
  total: 57,
  severity_counts: { critical: 2, high: 9, medium: 21, low: 25 },
  status_counts: { open: 14, acknowledged: 6, snoozed: 3, resolved: 31, accepted: 3 },
  awaiting_approval_count: 4,
  fixes_applied_this_week: 2,
};

// T12 — the fleet's seen sandboxes: one evented, one scan-only (NULL
// last_detected_at — "a scan is NOT a detection", per the service type).
const WORKSPACES = {
  items: [
    { workspace_id: '0335d2c1da49', event_count: 12, last_detected_at: '2026-12-15T09:00:00Z' },
    { workspace_id: 'a1b2c3d4e5f6', event_count: 0, last_detected_at: null },
  ],
  total: 2,
};

// Location probe: proves row clicks NEVER navigate (row clicks open in place).
let latestLocation = '';
const LocationProbe = () => {
  const location = useLocation();
  latestLocation = `${location.pathname}${location.search}`;
  return null;
};

const renderPage = (initialPath = '/drift') =>
  render(
    <MemoryRouter initialEntries={[initialPath]}>
      <LocationProbe />
      <DriftWorkspacePage />
    </MemoryRouter>,
  );

beforeEach(() => {
  cleanup();
  latestLocation = '';
  drift.listEvents.mockReset();
  drift.getSummary.mockReset();
  drift.getEvent.mockReset();
  drift.ackEvent.mockReset();
  drift.snoozeEvent.mockReset();
  drift.resolveEvent.mockReset();
  drift.acceptEvent.mockReset();
  drift.triggerScan.mockReset();
  drift.listWorkspaces.mockReset();
  remediation.proposeRemediationForDrift.mockReset();
  svc.listProposals.mockReset();
  svc.getProposal.mockReset();
  svc.getProposalTimeline.mockReset();
  svc.approveProposal.mockReset();
  svc.rejectProposal.mockReset();
  svc.rollbackProposal.mockReset();
  svc.retryApply.mockReset();
  (toast.success as ReturnType<typeof vi.fn>).mockClear();
  (toast.error as ReturnType<typeof vi.fn>).mockClear();
  drift.listEvents.mockResolvedValue({ items: [EVENT], total: 1 });
  drift.getSummary.mockResolvedValue(SUMMARY);
  drift.getEvent.mockResolvedValue(EVENT);
  drift.ackEvent.mockResolvedValue({ ...EVENT, effective_status: 'acknowledged' });
  drift.acceptEvent.mockResolvedValue({ ...EVENT, effective_status: 'accepted' });
  drift.snoozeEvent.mockResolvedValue({ ...EVENT, effective_status: 'snoozed' });
  drift.resolveEvent.mockResolvedValue({ ...EVENT, effective_status: 'resolved' });
  remediation.proposeRemediationForDrift.mockResolvedValue(PROPOSAL);
  svc.listProposals.mockResolvedValue([PROPOSAL]);
  svc.getProposal.mockResolvedValue(PROPOSAL);
  svc.getProposalTimeline.mockResolvedValue([]);
  svc.approveProposal.mockResolvedValue({ item: PROPOSAL, apply_queued: false, decision: {} });
  svc.rejectProposal.mockResolvedValue({ item: PROPOSAL, decision: {} });
  svc.rollbackProposal.mockResolvedValue({ item: PROPOSAL, rollback: {} });
  svc.retryApply.mockResolvedValue({ item: { ...PROPOSAL, status: 'approved' }, apply_queued: true });
  drift.listWorkspaces.mockResolvedValue(WORKSPACES);
  trends.props = null;
  channels.props = null;
});

// T10 deadline cases run on fake timers; never leak them into the real-timer tests.
afterEach(() => {
  vi.useRealTimers();
});

describe('DriftWorkspacePage', () => {
  it('needs-me default fetches open events and drafted/gated proposals scoped to the project', async () => {
    drift.listEvents.mockResolvedValue({ items: [EVENT_CRITICAL, EVENT, AGGREGATE], total: 3 });
    svc.listProposals.mockResolvedValue([PROPOSAL, ORPHAN]);
    const { container } = renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());

    // The STAGE supplies `status`; the active project scopes BOTH queries.
    await waitFor(() =>
      expect(drift.listEvents).toHaveBeenCalledWith(
        expect.objectContaining({
          status: ['open'],
          project_id: 'proj-alpha',
          workspace_id: undefined,
        }),
      ),
    );
    expect(svc.listProposals).toHaveBeenCalledWith(undefined, 'proj-alpha');

    // needs-me order: severity DESC (critical first), oldest detection first
    // within a severity; orphan proposals trail, ordered by created_at.
    const rowTestids = Array.from(
      container.querySelectorAll('button[data-testid^="ws-row-"]'),
    ).map((node) => node.getAttribute('data-testid'));
    // The aggregate ties evt-1 on severity AND detected_at — stable sort keeps
    // the server order, so it follows evt-1 before the orphan proposal.
    expect(rowTestids).toEqual([
      'ws-row-evt-c',
      'ws-row-evt-1',
      'ws-row-evt-agg',
      'ws-row-prop-orphan',
    ]);
  });

  it('event row carries the attached-proposal chip with gates and approval wording', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-chip-evt-1')).toBeInTheDocument());
    expect(screen.getByTestId('ws-row-chip-evt-1')).toHaveTextContent(
      'AI fix proposed — gates 5/5 — awaiting your approval',
    );
  });

  it('orphan proposals render as standalone rows with a status pill', async () => {
    svc.listProposals.mockResolvedValue([ORPHAN]);
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-prop-orphan')).toBeInTheDocument());
    expect(screen.getByTestId('ws-row-status-prop-orphan')).toHaveTextContent('drafted');
    expect(screen.getByTestId('ws-row-title-prop-orphan')).toHaveTextContent(
      'Converge SG ingress to code',
    );
  });

  it('deep link ?event=<id> fetches by id when absent from the page and opens the detail', async () => {
    drift.listEvents.mockResolvedValue({ items: [], total: 0 });
    renderPage('/drift?event=evt-1');

    await waitFor(() => expect(drift.getEvent).toHaveBeenCalledWith('evt-1'));
    await waitFor(() => expect(screen.getByTestId('ws-detail-title')).toHaveTextContent('aws_instance.web'));
  });

  it('deep link ?proposal=<id> opens the proposal detail (real card mounted)', async () => {
    svc.listProposals.mockResolvedValue([]);
    renderPage('/drift?proposal=prop-42');

    await waitFor(() => expect(svc.getProposal).toHaveBeenCalledWith('prop-42'));
    await waitFor(() =>
      expect(screen.getByTestId('ws-proposal-detail')).toHaveTextContent('Converge SG ingress to code'),
    );
  });

  it('?stage=fixing shows approved proposals and skips the events fetch', async () => {
    svc.listProposals.mockResolvedValue([APPROVED]);
    renderPage('/drift?stage=fixing');

    await waitFor(() => expect(screen.getByTestId('ws-row-prop-approved')).toBeInTheDocument());
    expect(drift.listEvents).not.toHaveBeenCalled();
    // Proposal-only stages have no event set to measure — no heat strip.
    expect(screen.queryByTestId('ws-severity-heat-strip')).not.toBeInTheDocument();
    // Proposal-only stages have nothing to measure — no summary fetch either.
    expect(drift.getSummary).not.toHaveBeenCalled();
  });

  it('clicking a stage segment syncs ?stage= and re-queries', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-stage-fixing'));

    await waitFor(() => expect(latestLocation.endsWith('stage=fixing')).toBe(true));
    await waitFor(() => expect(svc.listProposals.mock.calls.length).toBeGreaterThanOrEqual(2));
    expect(screen.getByTestId('ws-stage-fixing')).toHaveAttribute('aria-pressed', 'true');
  });

  it('row click opens the detail IN PLACE — no navigation', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    expect(latestLocation).toBe('/drift');

    fireEvent.click(screen.getByTestId('ws-row-evt-1'));

    expect(screen.getByTestId('ws-detail-panel')).toBeInTheDocument();
    expect(screen.getByTestId('ws-detail-title')).toHaveTextContent('aws_instance.web');
    expect(latestLocation).toBe('/drift');
  });

  it('a failed load renders the ERROR panel, never an empty list; retry re-queries', async () => {
    let failLoad: ((err: Error) => void) | undefined;
    drift.listEvents.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          failLoad = reject;
        }),
    );
    renderPage();

    // LOADING is its own picture — not an empty inbox.
    expect(screen.getByTestId('ws-loading-state')).toBeInTheDocument();

    failLoad?.(new Error('DRIFT_QUERY_FAILED'));
    await waitFor(() => expect(screen.getByTestId('ws-error-state')).toBeInTheDocument());
    expect(screen.getByTestId('ws-error-state')).toHaveTextContent('DRIFT_QUERY_FAILED');
    expect(screen.queryByTestId('ws-empty-state')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('ws-retry-button'));
    await waitFor(() => expect(drift.listEvents).toHaveBeenCalledTimes(2));
  });

  it('filter changes re-query the SERVER with params', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.change(screen.getByTestId('ws-address-input'), {
      target: { value: 'aws_instance' },
    });
    fireEvent.click(screen.getByTestId('ws-severity-high'));

    await waitFor(() =>
      expect(drift.listEvents).toHaveBeenLastCalledWith(
        expect.objectContaining({
          resource_address: 'aws_instance',
          severity: ['high'],
          // The STAGE, not a chip, supplies the status filter.
          status: ['open'],
        }),
      ),
    );
  });

  it('Propose AI fix commissions the proposal and toasts WITHOUT navigating', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));
    fireEvent.click(screen.getByTestId('ws-propose-fix'));

    await waitFor(() =>
      expect(remediation.proposeRemediationForDrift).toHaveBeenCalledWith({
        project_id: 'proj-alpha',
        drift_event_id: 'evt-1',
        trigger: 'drift:aws_instance.web',
      }),
    );
    expect(toast.success).toHaveBeenCalled();
    // T7: the SAME page keeps owning the selection — only ?proposal= appears;
    // the pathname never changes (no jump to another inbox).
    await waitFor(() => expect(latestLocation).toContain('proposal=prop-42'));
    expect(latestLocation.split('?')[0]).toBe('/drift');

    // Failure variant: the SERVER'S words surface, never a fabricated success.
    cleanup();
    (toast.success as ReturnType<typeof vi.fn>).mockClear();
    remediation.proposeRemediationForDrift.mockRejectedValue(new Error('REMEDIATION_DRAFT_FAILED'));
    renderPage();
    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));
    fireEvent.click(screen.getByTestId('ws-propose-fix'));

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith('REMEDIATION_DRAFT_FAILED'),
    );
    expect(toast.success).not.toHaveBeenCalled();
    expect(latestLocation).toBe('/drift');
  });

  it('acknowledging patches the row from effective_status', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));
    fireEvent.click(screen.getByTestId('ws-more-triage'));
    fireEvent.click(screen.getByTestId('ws-ack-button'));

    await waitFor(() => expect(drift.ackEvent).toHaveBeenCalledWith('evt-1'));
    await waitFor(() =>
      expect(screen.getByTestId('ws-row-status-evt-1')).toHaveTextContent('acknowledged'),
    );
  });

  it('feeds the trends section the active project', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('drift-trends-stub')).toBeInTheDocument());
    expect(trends.props).toMatchObject({ projectId: 'proj-alpha' });
  });

  it('Advanced free-text still queues a probe for the typed sandbox', async () => {
    drift.triggerScan.mockResolvedValue({ enqueued: 1, queue: 'drift' });
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-run-scan')).toBeInTheDocument());
    // Manual entry lives behind the disclosure now (T12).
    fireEvent.click(screen.getByTestId('ws-advanced-toggle'));
    fireEvent.change(screen.getByTestId('ws-workspace-input'), {
      target: { value: '0335d2c1da49' },
    });
    fireEvent.click(screen.getByTestId('ws-run-scan'));

    await waitFor(() =>
      expect(drift.triggerScan).toHaveBeenCalledWith({ workspace_id: '0335d2c1da49' }),
    );
  });

  it('Alert-channels and Monitoring-schedule buttons mount their panels', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-alert-channels')).toBeInTheDocument());
    // The trends + shadow sections are mounted below the grid from the start.
    expect(screen.getByTestId('drift-trends-stub')).toBeInTheDocument();
    expect(screen.getByTestId('shadow-infra-stub')).toBeInTheDocument();
    expect(screen.queryByTestId('monitoring-panel-stub')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('ws-alert-channels'));
    expect(screen.getByTestId('channels-panel-stub')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('ws-monitoring-schedule'));
    expect(screen.getByTestId('monitoring-panel-stub')).toBeInTheDocument();

    fireEvent.click(screen.getByText('close monitoring'));
    expect(screen.queryByTestId('monitoring-panel-stub')).not.toBeInTheDocument();
  });

  // --- T7: the propose→review handoff closes IN PLACE (no page jump) -------

  it('Propose AI fix commissions a proposal and selects it in place (?proposal=<id>, no page jump)', async () => {
    const commissioned: RemediationProposal = {
      ...PROPOSAL,
      id: 'prop-new',
      drift_event_id: 'evt-1',
      status: 'drafted',
    };
    remediation.proposeRemediationForDrift.mockResolvedValue(commissioned);
    svc.getProposal.mockResolvedValue(commissioned);
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));
    fireEvent.click(screen.getByTestId('ws-propose-fix'));

    await waitFor(() =>
      expect(remediation.proposeRemediationForDrift).toHaveBeenCalledWith({
        project_id: 'proj-alpha',
        drift_event_id: 'evt-1',
        trigger: 'drift:aws_instance.web',
      }),
    );
    // The commissioned card mounts IN THIS pane with the returned proposal…
    await waitFor(() => expect(screen.getByTestId('ws-proposal-detail')).toHaveTextContent('prop-new'));
    // …selected via ?proposal=<id>, and the pathname NEVER changed.
    await waitFor(() => expect(latestLocation).toContain('proposal=prop-new'));
    expect(latestLocation.split('?')[0]).toBe('/drift');
  });

  it('Failed propose keeps the operator on the event (no ?proposal= written)', async () => {
    remediation.proposeRemediationForDrift.mockRejectedValue(
      new Error('HTTP 503 — broker unavailable'),
    );
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));
    fireEvent.click(screen.getByTestId('ws-propose-fix'));

    // The SERVER'S words surface; the operator stays on the event detail and
    // no proposal selection is ever written to the URL.
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith('HTTP 503 — broker unavailable'),
    );
    expect(latestLocation).toBe('/drift');
    expect(screen.getByTestId('ws-detail-title')).toHaveTextContent('aws_instance.web');
  });

  it("The card's drift link selects the originating event (?event=<id>)", async () => {
    renderPage('/drift?proposal=prop-42');

    await waitFor(() => expect(screen.getByTestId('ws-proposal-detail')).toBeInTheDocument());
    const link = await screen.findByTestId('proposal-drift-link');
    expect(link).toHaveTextContent('drift evt-1');

    fireEvent.click(link);

    await waitFor(() => expect(latestLocation).toContain('event=evt-1'));
    expect(latestLocation).not.toContain('proposal=');
    expect(latestLocation.split('?')[0]).toBe('/drift');
    await waitFor(() => expect(screen.getByTestId('ws-detail-title')).toHaveTextContent('aws_instance.web'));
  });

  // --- T9: the Decide section (reconciliation-direction chooser) -----------

  it('Decide section offers three consequence-labelled options and keeps the bulk snooze button', async () => {
    renderPage();
    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));

    expect(screen.getByTestId('ws-decide-section')).toBeInTheDocument();
    expect(screen.getByTestId('ws-decide-section')).toHaveTextContent('Revert to code');
    expect(screen.getByTestId('ws-decide-section')).toHaveTextContent('Accept into code');
    expect(screen.getByTestId('ws-decide-section')).toHaveTextContent('Exception');
    // Consequence copy states what each direction DOES before committing.
    expect(screen.getByTestId('ws-decide-section')).toHaveTextContent(/reverts the fleet/i);
    expect(screen.getByTestId('ws-decide-section')).toHaveTextContent(/intentional/i);
    expect(screen.getByTestId('ws-decide-section')).toHaveTextContent(/auditor/i);
    // The bulk shortcut stays in the HEADER — demotion applies per-event only.
    expect(screen.getByTestId('ws-snooze-all-low')).toBeInTheDocument();
  });

  it('Accept into code calls acceptEvent with the note, toasts the new status, and the event lands in Dismissed', async () => {
    renderPage();
    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));

    fireEvent.change(screen.getByTestId('ws-accept-note'), {
      target: { value: 'intentional tag change — accepted into code' },
    });
    fireEvent.click(screen.getByTestId('ws-accept-button'));

    await waitFor(() =>
      expect(drift.acceptEvent).toHaveBeenCalledWith(
        'evt-1',
        'intentional tag change — accepted into code',
      ),
    );
    // The toast NAMES the new status; the patched row badges it.
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(expect.stringContaining("'accepted'")),
    );
    expect(screen.getByTestId('ws-row-status-evt-1')).toHaveTextContent('accepted');
    // Triaging the last open event clears the inbox — the event left needs-me.
    expect(screen.getByTestId('ws-inbox-cleared')).toBeInTheDocument();

    // 'accepted' is Dismissed-stage membership: switching stages re-queries with
    // the dismissed status list and the row renders there.
    drift.listEvents.mockResolvedValue({
      items: [{ ...EVENT, status: 'accepted', effective_status: 'accepted' }],
      total: 1,
    });
    fireEvent.click(screen.getByTestId('ws-stage-dismissed'));
    await waitFor(() =>
      expect(drift.listEvents).toHaveBeenLastCalledWith(
        expect.objectContaining({ status: ['resolved', 'acknowledged', 'snoozed', 'accepted'] }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId('ws-row-status-evt-1')).toHaveTextContent('accepted'),
    );
  });

  it('Accept failure surfaces the server message and leaves the event open', async () => {
    drift.acceptEvent.mockRejectedValue(new Error('DRIFT_UPDATE_FAILED'));
    renderPage();
    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));
    fireEvent.click(screen.getByTestId('ws-accept-button'));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('DRIFT_UPDATE_FAILED'));
    expect(toast.success).not.toHaveBeenCalled();
    expect(screen.getByTestId('ws-row-status-evt-1')).toHaveTextContent('open');
  });

  it('Exception pre-fills an ignore_changes note and resolves with it', async () => {
    renderPage();
    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));

    // The suggestion is pre-filled and names the lever the exception silences.
    const noteField = screen.getByTestId('ws-exception-note') as HTMLTextAreaElement;
    expect(noteField.value).toContain('ignore_changes');

    fireEvent.click(screen.getByTestId('ws-exception-button'));
    await waitFor(() =>
      expect(drift.resolveEvent).toHaveBeenCalledWith(
        'evt-1',
        expect.stringContaining('ignore_changes'),
      ),
    );
  });

  it('More triage menu hides Acknowledge/Snooze until opened; snooze works from it', async () => {
    renderPage();
    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));

    // Demoted: absent until the operator opens the menu.
    expect(screen.queryByTestId('ws-ack-button')).not.toBeInTheDocument();
    expect(screen.queryByTestId('ws-snooze-24')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('ws-more-triage'));
    expect(screen.getByTestId('ws-ack-button')).toBeInTheDocument();
    expect(screen.getByTestId('ws-snooze-24')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('ws-snooze-24'));
    await waitFor(() => expect(drift.snoozeEvent).toHaveBeenCalledWith('evt-1', 24));
    await waitFor(() =>
      expect(screen.getByTestId('ws-row-status-evt-1')).toHaveTextContent('snoozed'),
    );
  });

  it('resolved and accepted events disable the Decide section', async () => {
    drift.listEvents.mockResolvedValue({
      items: [{ ...EVENT, status: 'accepted', effective_status: 'accepted' }],
      total: 1,
    });
    renderPage('/drift?stage=dismissed');
    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));

    expect(screen.getByTestId('ws-propose-fix')).toBeDisabled();
    expect(screen.getByTestId('ws-accept-button')).toBeDisabled();
    expect(screen.getByTestId('ws-exception-button')).toBeDisabled();
    // The demoted triage actions are closed too (backend 409s after closure).
    fireEvent.click(screen.getByTestId('ws-more-triage'));
    expect(screen.getByTestId('ws-ack-button')).toBeDisabled();
    expect(screen.getByTestId('ws-snooze-24')).toBeDisabled();
  });

  // --- T11: fleet-wide posture strip ---------------------------------------

  it('posture strip widths and counts come from the SERVER summary, not the loaded rows', async () => {
    // Loaded page holds ONE high-severity event and ZERO critical rows — if the
    // strip were client-derived, the critical segment would not exist at all.
    drift.listEvents.mockResolvedValue({ items: [EVENT], total: 1 });
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());

    // Server-scoped call: active project + the STAGE's status list, no paging.
    await waitFor(() =>
      expect(drift.getSummary).toHaveBeenCalledWith(
        expect.objectContaining({ project_id: 'proj-alpha', status: ['open'] }),
      ),
    );

    // Widths derive from summary.total (2/57, 9/57), NOT from the loaded page.
    const criticalWidth = parseFloat(screen.getByTestId('ws-heat-segment-critical').style.width);
    expect(criticalWidth).toBeCloseTo((2 / 57) * 100, 1);
    const highWidth = parseFloat(screen.getByTestId('ws-heat-segment-high').style.width);
    expect(highWidth).toBeCloseTo((9 / 57) * 100, 1);

    // Legend shows SERVER counts; the critical row was never loaded.
    expect(screen.getByTestId('ws-heat-legend-critical')).toHaveTextContent('critical: 2');
    expect(screen.getByTestId('ws-heat-legend-low')).toHaveTextContent('low: 25');

    // Counters match the summary payload verbatim.
    expect(screen.getByTestId('ws-awaiting-approval-count')).toHaveTextContent('awaiting approval: 4');
    expect(screen.getByTestId('ws-fixed-this-week-count')).toHaveTextContent('fixed this week: 2');
  });

  it('clicking the critical heat segment toggles the severity filter and re-queries events AND summary', async () => {
    renderPage();
    await waitFor(() => expect(screen.getByTestId('ws-heat-segment-critical')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('ws-heat-segment-critical'));

    // The filter chip and the segment mirror the same state…
    await waitFor(() =>
      expect(screen.getByTestId('ws-severity-critical')).toHaveAttribute('aria-pressed', 'true'),
    );
    // …and BOTH queries re-fire with the narrowed severity.
    await waitFor(() =>
      expect(drift.listEvents).toHaveBeenLastCalledWith(expect.objectContaining({ severity: ['critical'] })),
    );
    await waitFor(() =>
      expect(drift.getSummary).toHaveBeenLastCalledWith(expect.objectContaining({ severity: ['critical'] })),
    );

    // Clicking again untoggles.
    fireEvent.click(screen.getByTestId('ws-heat-segment-critical'));
    await waitFor(() =>
      expect(screen.getByTestId('ws-severity-critical')).toHaveAttribute('aria-pressed', 'false'),
    );
  });

  it('a failed summary load degrades the strip (hides counts) WITHOUT blanking the list', async () => {
    drift.getSummary.mockRejectedValue(new Error('DRIFT_SUMMARY_QUERY_FAILED'));
    renderPage();

    // The LIST is unaffected — rows render, no workspace error panel.
    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    expect(screen.queryByTestId('ws-error-state')).not.toBeInTheDocument();

    // The strip degrades honestly: no segments, no counts, no fabricated zeros.
    expect(screen.getByTestId('ws-summary-unavailable')).toBeInTheDocument();
    expect(screen.queryByTestId('ws-heat-segment-critical')).not.toBeInTheDocument();
    expect(screen.queryByTestId('ws-awaiting-approval-count')).not.toBeInTheDocument();
    expect(screen.queryByTestId('ws-heat-legend-critical')).not.toBeInTheDocument();
  });

  it('triaging an event refreshes the posture strip', async () => {
    renderPage();
    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    const callsBefore = drift.getSummary.mock.calls.length;

    fireEvent.click(screen.getByTestId('ws-row-evt-1'));
    fireEvent.click(screen.getByTestId('ws-more-triage'));
    fireEvent.click(screen.getByTestId('ws-ack-button'));

    await waitFor(() => expect(drift.ackEvent).toHaveBeenCalledWith('evt-1'));
    await waitFor(() =>
      expect(drift.getSummary.mock.calls.length).toBeGreaterThan(callsBefore),
    );
  });
// --- T10: approval safety + the apply state machine -------------------------

it('a dangerous blast radius demands an explicit confirm before approveProposal fires', async () => {
  svc.listProposals.mockResolvedValue([DANGEROUS]);
  svc.getProposal.mockResolvedValue(DANGEROUS);
  svc.approveProposal.mockResolvedValue({
    item: { ...DANGEROUS, status: 'approved' },
    apply_queued: true,
    decision: {},
  });
  renderPage('/drift?proposal=prop-danger');

  await waitFor(() => expect(screen.getByTestId('ws-proposal-detail')).toBeInTheDocument());
  fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

  // THE GATE: nothing reaches the service until the operator confirms.
  expect(svc.approveProposal).not.toHaveBeenCalled();
  const dialog = screen.getByRole('dialog');
  expect(dialog).toHaveTextContent('2 resources destroyed');
  expect(dialog).toHaveTextContent('+$9.99/mo');
  expect(dialog).toHaveTextContent('prod, staging');

  fireEvent.click(screen.getByRole('button', { name: 'Apply changes' }));
  await waitFor(() => expect(svc.approveProposal).toHaveBeenCalledWith('prop-danger', undefined));
});

it('safe blast approves in one click and the pane narrates applying→applied', async () => {
  svc.listProposals.mockResolvedValue([]);
  svc.getProposal
    .mockResolvedValueOnce(PROPOSAL) // deep-link fetch-by-id
    .mockResolvedValueOnce(PROPOSAL) // detail-pane fetch
    .mockResolvedValueOnce({ ...PROPOSAL, status: 'approved' }) // poll tick 1
    .mockResolvedValue({ ...PROPOSAL, status: 'applied' }); // poll tick 2+
  svc.approveProposal.mockResolvedValue({
    item: { ...PROPOSAL, status: 'approved' },
    apply_queued: true,
    decision: {},
  });
  renderPage('/drift?proposal=prop-42');

  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument(),
  );
  fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

  // Safe proposal: NO dialog, single click, the approve landed.
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  await waitFor(() => expect(svc.approveProposal).toHaveBeenCalledWith('prop-42', undefined), {
    timeout: 5000,
  });
  expect(toast.success).toHaveBeenCalledWith(expect.stringContaining("'approved'"));

  // 'approved' is NOT terminal for the apply lifecycle: the pane says so.
  await waitFor(
    () =>
      expect(screen.getByTestId('ws-applying-banner')).toHaveTextContent(
        'Approved — applying changes…',
      ),
    { timeout: 5000 },
  );

  // The lifecycle lands on 'applied' — terminal: the watch stops, copy flips.
  await waitFor(
    () => expect(screen.getByTestId('ws-applied-banner')).toHaveTextContent('Applied'),
    { timeout: 8000 },
  );
  const callsAfterApplied = svc.getProposal.mock.calls.length;
  await new Promise((resolve) => setTimeout(resolve, PROPOSAL_POLL_INTERVAL_MS + 500));
  await waitFor(() => expect(screen.getByTestId('ws-applied-banner')).toBeInTheDocument());
  expect(svc.getProposal.mock.calls.length).toBe(callsAfterApplied);
}, 20000);

it('the 30s deadline leaves an honest stuck offer; Retry re-queues and resumes the watch', async () => {
  vi.useFakeTimers();
  svc.listProposals.mockResolvedValue([]);
  svc.getProposal
    .mockResolvedValueOnce(PROPOSAL) // deep-link fetch
    .mockResolvedValueOnce(PROPOSAL) // detail fetch — the card must be DECIDABLE
    .mockResolvedValue({ ...PROPOSAL, status: 'approved' }); // every poll tick
  svc.approveProposal.mockResolvedValue({
    item: { ...PROPOSAL, status: 'approved' },
    apply_queued: true,
    decision: {},
  });
  renderPage('/drift?proposal=prop-42');

  // Drain the deep-link + detail fetch chains (pure promises — no timers).
  // If this prove inadequate, the stronger variant is:
  //   await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  await act(async () => {});
  expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
  await act(async () => {}); // approve resolves; the watch schedules its first tick
  expect(screen.getByTestId('ws-applying-banner')).toBeInTheDocument();

  // 16 × 2s = 32s ≥ the 30s deadline; every tick still reports 'approved'.
  for (let i = 0; i < 16; i += 1) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PROPOSAL_POLL_INTERVAL_MS);
    });
  }
  expect(screen.getByTestId('ws-apply-stuck')).toHaveTextContent(/Apply failed or stuck/i);
  expect(screen.queryByTestId('ws-applying-banner')).not.toBeInTheDocument();

  // Retry re-queues (apply_queued:true) → the watch resumes from 'applying'.
  fireEvent.click(screen.getByTestId('ws-apply-retry'));
  await act(async () => {});
  expect(svc.retryApply).toHaveBeenCalledWith('prop-42');
  expect(toast.success).toHaveBeenCalledWith(expect.stringContaining('Apply re-queued'));
  expect(screen.queryByTestId('ws-apply-stuck')).not.toBeInTheDocument();
  expect(screen.getByTestId('ws-applying-banner')).toBeInTheDocument();

  // The resumed watch lands the terminal status.
  svc.getProposal.mockResolvedValue({ ...PROPOSAL, status: 'applied' });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(PROPOSAL_POLL_INTERVAL_MS);
  });
  expect(screen.getByTestId('ws-applied-banner')).toHaveTextContent('Applied');
});

it('a broker refusal on retry is disclosed and leaves the stuck offer standing', async () => {
  vi.useFakeTimers();
  svc.listProposals.mockResolvedValue([]);
  svc.getProposal
    .mockResolvedValueOnce(PROPOSAL)
    .mockResolvedValueOnce(PROPOSAL)
    .mockResolvedValue({ ...PROPOSAL, status: 'approved' });
  svc.approveProposal.mockResolvedValue({
    item: { ...PROPOSAL, status: 'approved' },
    apply_queued: true,
    decision: {},
  });
  svc.retryApply.mockResolvedValue({
    item: { ...PROPOSAL, status: 'approved' },
    apply_queued: false,
  });
  renderPage('/drift?proposal=prop-42');

  await act(async () => {});
  fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
  await act(async () => {});
  for (let i = 0; i < 16; i += 1) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PROPOSAL_POLL_INTERVAL_MS);
    });
  }
  expect(screen.getByTestId('ws-apply-stuck')).toBeInTheDocument();

  const pollsBefore = svc.getProposal.mock.calls.length;
  fireEvent.click(screen.getByTestId('ws-apply-retry'));
  await act(async () => {});

  expect(svc.retryApply).toHaveBeenCalledWith('prop-42');
  expect(toast.error).toHaveBeenCalledWith(
    expect.stringContaining('could not be re-queued'),
  );
  // Disclosed, not swallowed: the offer stays and NO new watch was started.
  expect(screen.getByTestId('ws-apply-stuck')).toBeInTheDocument();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(PROPOSAL_POLL_INTERVAL_MS * 2);
  });
  expect(svc.getProposal.mock.calls.length).toBe(pollsBefore);
});

  // --- T12: workspace picker + one-click scan ---------------------------------

  it('workspace picker lists the fleet workspaces from the service', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    // Scoped to the active project (kanban t_e9c35496 doctrine).
    expect(drift.listWorkspaces).toHaveBeenCalledWith('proj-alpha');
    expect(screen.getByRole('option', { name: '0335d2c1da49 \u2014 12 events' })).toBeInTheDocument();
    // Scan-only sandbox: "a scan is NOT a detection" — labelled, not date-stamped.
    expect(screen.getByRole('option', { name: 'a1b2c3d4e5f6 \u2014 scanned' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'All workspaces' })).toHaveValue('');
  });

  it('selecting a workspace filters events and feeds Run-scan with no typing', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.change(screen.getByTestId('ws-workspace-select'), { target: { value: '0335d2c1da49' } });
    await waitFor(() =>
      expect(drift.listEvents).toHaveBeenLastCalledWith(expect.objectContaining({ workspace_id: '0335d2c1da49' })),
    );

    drift.triggerScan.mockResolvedValue({ enqueued: 1, queue: 'drift' });
    // No typing anywhere: the manual entry stays behind the closed disclosure.
    expect(screen.queryByTestId('ws-workspace-input')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('ws-run-scan'));

    await waitFor(() =>
      expect(drift.triggerScan).toHaveBeenCalledWith({ workspace_id: '0335d2c1da49' }),
    );
  });

  it('no selection with an active project offers a fleet sweep confirm before triggerScan({all:true})', async () => {
    drift.triggerScan.mockResolvedValue({ enqueued: 3, queue: 'drift' });
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-run-scan'));

    // GATE: nothing is queued without confirmation — the offer comes first.
    expect(drift.triggerScan).not.toHaveBeenCalled();
    const dialog = screen.getByRole('dialog');
    // HONEST COPY: the backend sweep is FLEET-WIDE, not project-scoped.
    expect(dialog).toHaveTextContent(/EVERY due workspace in the fleet/i);

    fireEvent.click(screen.getByRole('button', { name: 'Sweep all' }));
    await waitFor(() => expect(drift.triggerScan).toHaveBeenCalledWith({ all: true }));
    expect(toast.success).toHaveBeenCalled();
  });

  it('cancelling the sweep offer queues nothing', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-run-scan'));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    // Assert the SERVICE, not dialog absence — framer-motion exit animations
    // can linger in jsdom.
    expect(drift.triggerScan).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
  });

  it('an empty workspace list renders the honest no-workspaces state, not a crash', async () => {
    drift.listWorkspaces.mockResolvedValue({ items: [], total: 0 });
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-workspaces-empty')).toBeInTheDocument());
    expect(screen.getByTestId('ws-workspaces-empty')).toHaveTextContent(/No workspaces seen yet/i);
    // The event list is UNAFFECTED by an empty picker source.
    expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument();
    expect(screen.queryByTestId('ws-error-state')).not.toBeInTheDocument();
    // Nothing to select while empty — the select honestly disables itself.
    expect(screen.getByTestId('ws-workspace-select')).toBeDisabled();
  });

  it('a failed workspace-list load degrades the picker WITHOUT blanking the list', async () => {
    drift.listWorkspaces.mockRejectedValue(new Error('WORKSPACES_QUERY_FAILED'));
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    expect(screen.getByTestId('ws-workspaces-error')).toHaveTextContent('WORKSPACES_QUERY_FAILED');
    expect(screen.queryByTestId('ws-error-state')).not.toBeInTheDocument();

    // Escape hatch: manual entry under Advanced still reaches the scan payload.
    drift.triggerScan.mockResolvedValue({ enqueued: 1, queue: 'drift' });
    fireEvent.click(screen.getByTestId('ws-advanced-toggle'));
    fireEvent.change(screen.getByTestId('ws-workspace-input'), {
      target: { value: 'deadbeefcafe' },
    });
    fireEvent.click(screen.getByTestId('ws-run-scan'));
    await waitFor(() =>
      expect(drift.triggerScan).toHaveBeenCalledWith({ workspace_id: 'deadbeefcafe' }),
    );
  });

  it('the selected workspace scopes the Alert-channels panel', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.change(screen.getByTestId('ws-workspace-select'), { target: { value: '0335d2c1da49' } });

    fireEvent.click(screen.getByTestId('ws-alert-channels'));
    expect(channels.props).toMatchObject({ workspaceId: '0335d2c1da49' });
  });

  // --- T13: ported coverage from the retired inbox suites -------------------

  // N1 — ported: "shows a loading skeleton, an error panel with retry, and an
  // empty message" (third picture). Loading+error+retry are already covered by
  // 'a failed load renders the ERROR panel…'; EMPTY was never asserted.
  it('an empty result set renders the EMPTY picture, not the loading or error ones', async () => {
    drift.listEvents.mockResolvedValue({ items: [], total: 0 });
    svc.listProposals.mockResolvedValue([]);
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-empty-state')).toBeInTheDocument());
    expect(screen.getByTestId('ws-empty-state')).toHaveTextContent(
      'No drift findings match this stage',
    );
    expect(screen.queryByTestId('ws-loading-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('ws-error-state')).not.toBeInTheDocument();
  });

  // N2 — ported: "mounts RemediationProposalCard with gates when a row is
  // clicked". The deep-link variant exists; the ROW-CLICK variant did not.
  it('clicking a proposal row fetches the detail and mounts the real card', async () => {
    svc.listProposals.mockResolvedValue([ORPHAN]);
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-prop-orphan')).toBeInTheDocument());
    expect(screen.queryByTestId('ws-proposal-detail')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('ws-row-prop-orphan'));

    await waitFor(() => expect(svc.getProposal).toHaveBeenCalledWith('prop-orphan'));
    const panel = screen.getByTestId('ws-proposal-detail');
    // The REAL card renders inside the detail pane: title + gate vocabulary.
    expect(panel).toHaveTextContent('Converge SG ingress to code');
    expect(within(panel).getByText('Policy')).toBeInTheDocument();
  });

  // N3 — ported: "rolls back an applied proposal, toasting the server answer".
  // Was entirely missing from the workspace suite.
  it('rolls back an applied proposal, toasting the server answer', async () => {
    const APPLIED: RemediationProposal = { ...PROPOSAL, status: 'applied' };
    svc.listProposals.mockResolvedValue([APPLIED]);
    svc.getProposal.mockResolvedValue(APPLIED);
    svc.rollbackProposal.mockResolvedValue({
      item: { ...APPLIED, status: 'rolled_back' },
      rollback: { restored: true },
    });
    renderPage('/drift?proposal=prop-42');

    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Rollback' })).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Rollback' }));

    await waitFor(() => expect(svc.rollbackProposal).toHaveBeenCalledWith('prop-42'));
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(expect.stringContaining('Rolled back')),
    );
  });

  // N4 — ported: "failed actions show the server error, not a fake success"
  // (approve-specific variant; accept/propose/retry failures are covered).
  it('a failed approve shows the SERVER error, not a fake success', async () => {
    svc.approveProposal.mockRejectedValue(
      new Error('Only project owners and admins can take remediation decisions.'),
    );
    renderPage('/drift?proposal=prop-42');

    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        'Only project owners and admins can take remediation decisions.',
      ),
    );
    expect(toast.success).not.toHaveBeenCalled();
  });

  // N5 — ported (unmapped-but-live): propose CTA blocked without project
  // binding. Deviation from the old fixture: uses EVENT (not the aggregate)
  // with project_id null — the page guard is purely `!event.project_id`, and
  // the regular-event detail pane deterministically renders the Decide section.
  it('blocks the propose CTA when the event has no project binding', async () => {
    drift.listEvents.mockResolvedValue({ items: [{ ...EVENT, project_id: null }], total: 1 });
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('ws-row-evt-1'));

    expect(screen.getByTestId('ws-propose-fix')).toBeDisabled();
    expect(screen.getByTestId('ws-propose-blocked')).toBeInTheDocument();
  });

  // N6 — ported (unmapped-but-live): the selected sandbox narrows the events
  // query WITHIN the active project (backend ANDs both predicates). Uses the
  // T12 picker (current UI); the old free-text box moved behind Advanced.
  it('scopes the events query to the selected sandbox ALONGSIDE the active project', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('ws-row-evt-1')).toBeInTheDocument());
    fireEvent.change(screen.getByTestId('ws-workspace-select'), {
      target: { value: '0335d2c1da49' },
    });

    await waitFor(() =>
      expect(drift.listEvents).toHaveBeenLastCalledWith(
        expect.objectContaining({
          project_id: 'proj-alpha',
          workspace_id: '0335d2c1da49',
        }),
      ),
    );
  });

  // --- T14: per-item lifecycle timeline ------------------------------------

  const TRAIL_ITEM = {
    id: 'audit-1',
    action: 'remediation.proposal.approved',
    actor_user_id: 'uid-owner',
    created_at: '2026-03-01T13:00:00+00:00',
    details: { comment: 'lgtm' },
  };

  it('opens the proposal timeline for the selected proposal', async () => {
    svc.getProposalTimeline.mockResolvedValue([TRAIL_ITEM]);
    renderPage('/drift?proposal=prop-42');

    // WAIT FOR THE RESOLVED STATE, not just the call — asserting between the
    // call and the promise resolution would race the loading line.
    await waitFor(() =>
      expect(screen.getByTestId('ws-proposal-timeline')).toHaveTextContent('Approved'),
    );
    expect(svc.getProposalTimeline).toHaveBeenCalledWith('prop-42');
    const trail = screen.getByTestId('ws-proposal-timeline');
    expect(within(trail).getByText('Human')).toBeInTheDocument();
    expect(within(trail).getByText('uid-owner')).toBeInTheDocument();
    expect(within(trail).getByText('comment: lgtm')).toBeInTheDocument();
  });

  it('shows the honest empty line for a proposal with no audit rows', async () => {
    renderPage('/drift?proposal=prop-42');
    await waitFor(() =>
      expect(screen.getByTestId('ws-proposal-timeline')).toHaveTextContent('No recorded events yet'),
    );
  });

  it('renders the timeline error honestly when the fetch fails', async () => {
    svc.getProposalTimeline.mockRejectedValue(new Error('backend exploded'));
    renderPage('/drift?proposal=prop-42');
    await waitFor(() => expect(screen.getByTestId('timeline-error')).toHaveTextContent('backend exploded'));
    // The pane itself survives: the proposal card still renders.
    expect(screen.getByTestId('ws-proposal-detail')).toHaveTextContent('Converge SG ingress to code');
  });

  it('event pane merges event milestones with the attached proposal timeline', async () => {
    // Default mocks: EVENT (open, evt-1) + PROPOSAL (drafted, drift_event_id
    // evt-1) => needs-me stage attaches it; deep link opens the event pane.
    svc.getProposalTimeline.mockResolvedValue([TRAIL_ITEM]);
    renderPage('/drift?event=evt-1');

    await waitFor(() =>
      expect(screen.getByTestId('ws-event-timeline')).toHaveTextContent('Approved'),
    );
    expect(svc.getProposalTimeline).toHaveBeenCalledWith('prop-42');
    const trail = screen.getByTestId('ws-event-timeline');
    expect(within(trail).getByText('Detected')).toBeInTheDocument();   // event column
    expect(within(trail).getAllByTestId('timeline-day').length).toBeGreaterThan(0);
  });
});
