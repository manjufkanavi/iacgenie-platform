// SPDX-License-Identifier: MPL-2.0
/**
 * RemediationProposalCard — the honesty + authority contract of F7.11.
 *
 * Covers the tri-state shell (error / loading / loaded), the role gate on
 * Approve-Reject-Rollback, the failed-gate block, the change-window indicators
 * (clock injected, never the wall clock) and the decision-mode diff overlay.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';

// Monaco never boots in unit tests: the diff preview's monaco calls are stubbed.
vi.mock('monaco-editor', () => ({
  editor: {
    defineTheme: () => undefined,
    setModelMarkers: () => undefined,
    setTheme: () => undefined,
    createDiffEditor: () => ({
      dispose: () => undefined,
      setModel: () => undefined,
    }),
    createModel: () => ({
      getValue: () => '',
      setValue: () => undefined,
      dispose: () => undefined,
    }),
  },
}));

import RemediationProposalCard from '../pipeline/RemediationProposalCard';
import type { RemediationProposalCardProps } from '../pipeline/RemediationProposalCard';
import type {
  GateId,
  GateResult,
  GateVerdict,
  ProposalStatus,
  RemediationProposal,
} from '../services/remediationService';

const GATE_IDS: GateId[] = ['g1', 'g2', 'g3', 'g4', 'critique'];

const gate = (id: GateId, verdict: GateVerdict, reasons: string[] = []): GateResult => ({
  gate: id,
  verdict,
  reasons,
  ran_at: '2024-01-08T09:05:00Z',
});

const allPass = (): GateResult[] => GATE_IDS.map((id) => gate(id, 'pass'));

/** Frozen clocks — the window logic must never consult the host time. */
const MON_10 = new Date(2024, 0, 8, 10, 0); // Monday, business hours
const SAT_10 = new Date(2024, 0, 13, 10, 0); // Saturday, outside Mon-Fri 09-17

const makeProposal = (overrides: Partial<RemediationProposal> = {}): RemediationProposal => ({
  id: 'prop-42',
  project_id: 'proj-7',
  drift_event_id: 'drift-99',
  status: 'gated',
  title: 'Converge SG ingress to code',
  summary: 'Restores tagged SSH ingress from the repo definition; no destroys expected.',
  diff_files: [
    {
      path: 'networking/sg.tf',
      before: 'cidr_blocks = ["0.0.0.0/0"]\n',
      after: 'cidr_blocks = ["10.0.0.0/8"]\n',
      added: 1,
      removed: 1,
    },
  ],
  impacted_resources: [
    {
      address: 'aws_security_group.web',
      type: 'aws_security_group',
      name: 'web',
      action: 'update',
      provider: 'aws',
    },
  ],
  gates: allPass(),
  blast_radius: {
    resources_added: 0,
    resources_changed: 1,
    resources_destroyed: 0,
    environments: ['prod'],
    estimated_cost_delta_usd: 0,
    notes: ['Single security group touched.'],
  },
  rollback_plan: {
    available: true,
    state_version: 'sv-2024-01-08',
    code_ref: 'abc1234',
    plan_artifact: 'artifacts/prop-42.plan',
    created_at: '2024-01-08T08:59:00Z',
    steps: ['Restore state snapshot sv-2024-01-08', 'Re-apply previous plan'],
  },
  change_windows: null,
  emergency_roles: ['owner'],
  created_by_agent: 'remediation-agent',
  created_at: '2024-01-08T09:00:00Z',
  approved_by: null,
  approved_at: null,
  window_ok: null,
  ...overrides,
});

const renderCard = (
  cardOverrides: Partial<RemediationProposalCardProps> = {},
  proposal: RemediationProposal | null = makeProposal()
) => {
  const props: RemediationProposalCardProps = {
    proposal,
    error: null,
    currentUserRole: 'admin',
    isEmergencyApprover: false,
    now: MON_10,
    busy: null,
    onApprove: vi.fn(),
    onReject: vi.fn(),
    onRollback: vi.fn(),
    ...cardOverrides,
  };
  render(<RemediationProposalCard {...props} />);
  return props;
};

const BUSINESS_WINDOWS = [{ days: [1, 2, 3, 4, 5], start: '09:00', end: '17:00' }];

describe('RemediationProposalCard', () => {
  it('shows only the failure when the server refused to answer', () => {
    renderCard({ error: 'HTTP 500 — remediation router unavailable' }, null);

    expect(screen.getByRole('alert')).toHaveTextContent('Could not load proposal.');
    expect(screen.getByText('HTTP 500 — remediation router unavailable')).toBeInTheDocument();
    // Nothing else sneaks in behind an error.
    expect(screen.queryByText('Converge SG ingress to code')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
    expect(screen.queryByText('Loading proposal…')).not.toBeInTheDocument();
  });

  it('announces a busy skeleton instead of inventing a proposal', () => {
    renderCard({}, null);

    expect(screen.getByText('Loading proposal…')).toBeInTheDocument();
    expect(screen.getByText('Loading proposal…').closest('[aria-busy="true"]')).not.toBeNull();
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
  });

  it('lets an admin approve a fully gated proposal with no window', () => {
    const props = renderCard();

    const approve = screen.getByRole('button', { name: 'Approve' });
    expect(approve).not.toBeDisabled();
    fireEvent.click(approve);
    expect(props.onApprove).toHaveBeenCalledTimes(1);

    // Server-derived facts are on screen, not decoration.
    expect(screen.getByText('prop-42')).toBeInTheDocument();
    expect(screen.getByText('remediation-agent')).toBeInTheDocument();
    expect(screen.getByText('5 of 5 gates passed')).toBeInTheDocument();
  });

  it('blocks a viewer and says why, without offering rollback', () => {
    renderCard({ currentUserRole: 'viewer' });

    expect(screen.getByRole('button', { name: 'Approve' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Reject' })).toBeDisabled();
    expect(screen.getByText('Requires admin role.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Rollback' })).not.toBeInTheDocument();
  });

  it('hard-blocks approval when a gate failed, even for an admin', () => {
    renderCard({
      currentUserRole: 'owner',
    }, makeProposal({ gates: [gate('g1', 'pass'), gate('g2', 'fail', ['public ingress opened'])] }));

    expect(screen.getByRole('alert')).toHaveTextContent('Approval blocked — 1 gate(s) failed.');
    expect(screen.getByRole('alert')).toHaveTextContent('Policy');
    expect(screen.getByRole('button', { name: 'Approve' })).toBeDisabled();
    expect(screen.getByText('Approval blocked by failed gate(s).')).toBeInTheDocument();
    // Rejection stays available: saying "no" is always safe.
    expect(screen.getByRole('button', { name: 'Reject' })).not.toBeDisabled();
  });

  it('flags a closed change window and disables approval', () => {
    const props = renderCard({ now: SAT_10 }, makeProposal({ change_windows: BUSINESS_WINDOWS }));

    // Twice on purpose: the banner states it, the disabled-control hint explains it.
    expect(
      screen.getAllByText('Outside change window — requires emergency approver.')
    ).not.toHaveLength(0);
    expect(screen.getByRole('button', { name: 'Approve' })).toBeDisabled();
    expect(props.onApprove).not.toHaveBeenCalled();
    // Saying "no" is never blocked by a window.
    expect(screen.getByRole('button', { name: 'Reject' })).not.toBeDisabled();
  });

  it('lets an emergency approver act outside the window', () => {
    const props = renderCard(
      { now: SAT_10, isEmergencyApprover: true },
      makeProposal({ change_windows: BUSINESS_WINDOWS })
    );

    const approve = screen.getByRole('button', { name: 'Approve' });
    expect(approve).not.toBeDisabled();
    fireEvent.click(approve);
    expect(props.onApprove).toHaveBeenCalledTimes(1);
  });

  it('confirms an open window in green and repeats the server verdict when it disagrees', () => {
    renderCard({}, makeProposal({ change_windows: BUSINESS_WINDOWS, window_ok: false }));

    expect(screen.getByText('Inside change window.')).toBeInTheDocument();
    expect(
      screen.getByText('Server reports this proposal outside its change window.')
    ).toBeInTheDocument();
  });

  it('rolls back an applied proposal and hides the decision buttons', () => {
    const props = renderCard({}, makeProposal({ status: 'applied' as ProposalStatus }));

    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Reject' })).not.toBeInTheDocument();

    const rollback = screen.getByRole('button', { name: 'Rollback' });
    expect(rollback).not.toBeDisabled();
    fireEvent.click(rollback);
    expect(props.onRollback).toHaveBeenCalledTimes(1);
  });

  it('collects an optional rejection reason before firing', () => {
    const props = renderCard();

    fireEvent.click(screen.getByRole('button', { name: 'Reject' }));
    const textarea = screen.getByLabelText(/Reason \(optional\)/);
    fireEvent.change(textarea, { target: { value: 'Wrong subnet for prod' } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm reject' }));

    expect(props.onReject).toHaveBeenCalledWith('Wrong subnet for prod');
  });

  it('omits the reason argument when the approver leaves it blank', () => {
    const props = renderCard();
    fireEvent.click(screen.getByRole('button', { name: 'Reject' }));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(props.onReject).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Reject' }));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm reject' }));
    expect(props.onReject).toHaveBeenCalledWith(undefined);
  });

  it('shows busy labels and locks every decision while a mutation is in flight', () => {
    renderCard({ busy: 'approve' });

    expect(screen.getByRole('button', { name: 'Approving…' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Reject' })).toBeDisabled();
  });

  it('states plainly when the server recorded no supporting analysis', () => {
    renderCard(
      {},
      makeProposal({ blast_radius: null, impacted_resources: [], rollback_plan: null })
    );

    expect(screen.getByText('No blast-radius analysis recorded for this proposal.')).toBeInTheDocument();
    expect(screen.getByText('No resource-level impact data recorded.')).toBeInTheDocument();
    expect(screen.getByText('No rollback artifact recorded.')).toBeInTheDocument();
  });

  it('warns when the rollback artifact is missing', () => {
    const noArtifact: NonNullable<RemediationProposal['rollback_plan']> = {
      available: false,
      state_version: null,
      code_ref: null,
      plan_artifact: null,
      created_at: null,
      steps: [],
    };
    renderCard({}, makeProposal({ rollback_plan: noArtifact }));

    expect(
      screen.getByText(
        'Rollback artifact not available — apply will not be reversible from this proposal.'
      )
    ).toBeInTheDocument();
  });

  it('prints the blast-radius figures exactly as the server reported them', () => {
    renderCard(
      {},
      makeProposal({
        blast_radius: {
          resources_added: 2,
          resources_changed: 1,
          resources_destroyed: 3,
          environments: ['prod', 'staging'],
          estimated_cost_delta_usd: 12.5,
          notes: ['Three destroys need a second approver.'],
        },
      })
    );

    expect(screen.getByText('Blast radius')).toBeInTheDocument();
    expect(screen.getByText('Added').nextElementSibling).toHaveTextContent('2');
    expect(screen.getByText('Changed').nextElementSibling).toHaveTextContent('1');
    // Destroys are the scary tile — they get the red treatment, not a neutral one.
    const destroyed = screen.getByText('Destroyed').parentElement as HTMLElement;
    expect(destroyed.textContent).toContain('3');
    expect(destroyed.className).toContain('red');
    expect(screen.getByText('prod, staging')).toBeInTheDocument();
    expect(screen.getByText('+$12.50/mo')).toBeInTheDocument();
    expect(screen.getByText('Three destroys need a second approver.')).toBeInTheDocument();
  });

  it('lays out the rollback artifact and its steps', () => {
    renderCard();

    expect(screen.getByText('Rollback plan')).toBeInTheDocument();
    expect(screen.getByText('sv-2024-01-08')).toBeInTheDocument();
    expect(screen.getByText('abc1234')).toBeInTheDocument();
    expect(screen.getByText('Restore state snapshot sv-2024-01-08')).toBeInTheDocument();
    expect(screen.getByText('Re-apply previous plan')).toBeInTheDocument();
  });

  it('opens the proposed diff in the proposal-flavoured modal', () => {
    renderCard();

    fireEvent.click(screen.getByRole('button', { name: 'View proposed diff' }));

    const dialog = screen.getByRole('dialog', { name: 'Remediation proposal' });
    expect(within(dialog).getByRole('heading', { name: 'Remediation proposal' })).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Approve' })).toBeInTheDocument();
    // A proposal is not a repair run: the repair-cycle controls are gone.
    expect(within(dialog).queryByRole('button', { name: /^Retry$/ })).not.toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: /^Revert$/ })).not.toBeInTheDocument();
    expect(within(dialog).getByText('networking/sg.tf')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Close repair diff' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('renders the drift fact as a clickable link when onDriftEventClick is wired', () => {
    const onDriftEventClick = vi.fn();
    renderCard({ onDriftEventClick });

    const link = screen.getByTestId('proposal-drift-link');
    expect(link).toHaveTextContent('drift drift-99');

    fireEvent.click(link);
    expect(onDriftEventClick).toHaveBeenCalledTimes(1);
    expect(onDriftEventClick).toHaveBeenCalledWith('drift-99');
  });

  it('keeps the drift fact as inert text when the prop is absent', () => {
    renderCard();

    expect(screen.queryByTestId('proposal-drift-link')).not.toBeInTheDocument();
    expect(screen.getByText('drift drift-99')).toBeInTheDocument();
  });

  it('omits the drift fact entirely when the proposal has no drift event', () => {
    renderCard({}, makeProposal({ drift_event_id: null }));

    expect(screen.queryByTestId('proposal-drift-link')).not.toBeInTheDocument();
    expect(screen.queryByText(/^drift /)).not.toBeInTheDocument();
  });
});
