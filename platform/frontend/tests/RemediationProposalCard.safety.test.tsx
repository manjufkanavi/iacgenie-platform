// SPDX-License-Identifier: MPL-2.0
/**
 * T10 — approval safety calibration for RemediationProposalCard.
 *
 * Contract pinned here: a DANGEROUS blast radius (resources destroyed, a
 * non-zero estimated cost delta, or more than one environment) restates its
 * concrete counts in a danger ConfirmDialog BEFORE onApprove fires, the
 * destructive label never auto-focuses (Cancel owns the initial focus), and
 * safe proposals keep the single-click path. Failed-gate blocking and the
 * window/emergency logic keep winning over everything.
 */
import { describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

// Monaco never boots in unit tests: the diff preview's monaco calls are stubbed
// (same block as RemediationProposalCard.test.tsx — the card loads
// RepairDiffModal -> monaco-themes -> monaco-editor at module scope).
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
  BlastRadius,
  GateId,
  GateResult,
  GateVerdict,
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

const BUSINESS_WINDOWS = [{ days: [1, 2, 3, 4, 5], start: '09:00', end: '17:00' }];

/** The SAFE baseline every danger case deviates from by exactly ONE clause. */
const SAFE_BLAST: BlastRadius = {
  resources_added: 0,
  resources_changed: 1,
  resources_destroyed: 0,
  environments: ['prod'],
  estimated_cost_delta_usd: 0,
  notes: [],
};

const makeProposal = (overrides: Partial<RemediationProposal> = {}): RemediationProposal => ({
  id: 'prop-42',
  project_id: 'proj-7',
  drift_event_id: 'drift-99',
  status: 'gated',
  title: 'Converge SG ingress to code',
  summary: 'Restores tagged SSH ingress from the repo definition; no destroys expected.',
  diff_files: [],
  impacted_resources: [],
  gates: allPass(),
  blast_radius: { ...SAFE_BLAST },
  rollback_plan: null,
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
  proposal: RemediationProposal | null = makeProposal(),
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

const dangerous = (blastOverrides: Partial<BlastRadius>): BlastRadius => ({
  ...SAFE_BLAST,
  ...blastOverrides,
});

describe('RemediationProposalCard — approval safety (T10)', () => {
  it('approves a safe proposal in a single click — no dialog', () => {
    const props = renderCard();

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    expect(props.onApprove).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('single-clicks when the server recorded no blast-radius analysis', () => {
    const props = renderCard({}, makeProposal({ blast_radius: null }));

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    expect(props.onApprove).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('asks before approving when resources will be destroyed, restating the count', () => {
    const props = renderCard(
      {},
      makeProposal({ blast_radius: dangerous({ resources_destroyed: 3 }) }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    expect(props.onApprove).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toHaveTextContent('3 resources destroyed');

    fireEvent.click(screen.getByRole('button', { name: 'Apply changes' }));
    expect(props.onApprove).toHaveBeenCalledTimes(1);
  });

  it('asks before approving a SINGULAR destroy count ("1 resource destroyed")', () => {
    renderCard({}, makeProposal({ blast_radius: dangerous({ resources_destroyed: 1 }) }));

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    expect(screen.getByRole('dialog')).toHaveTextContent('1 resource destroyed');
  });

  it('asks before approving when the estimated cost delta is non-zero (either direction)', () => {
    renderCard(
      {},
      makeProposal({ blast_radius: dangerous({ estimated_cost_delta_usd: 12.5 }) }),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(screen.getByRole('dialog')).toHaveTextContent('+$12.50/mo');
    cleanup();

    renderCard(
      {},
      makeProposal({ blast_radius: dangerous({ estimated_cost_delta_usd: -5 }) }),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(screen.getByRole('dialog')).toHaveTextContent('-$5.00/mo');
  });

  it('treats a null cost delta with one environment and no destroys as safe', () => {
    const props = renderCard(
      {},
      makeProposal({ blast_radius: dangerous({ estimated_cost_delta_usd: null }) }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    expect(props.onApprove).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('asks before approving when more than one environment is touched', () => {
    const props = renderCard(
      {},
      makeProposal({
        blast_radius: dangerous({ environments: ['prod', 'staging'] }),
      }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    expect(props.onApprove).not.toHaveBeenCalled();
    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveTextContent('2 environments');
    expect(dialog).toHaveTextContent('prod, staging');
  });

  it('combines every dangerous clause into one restatement', () => {
    renderCard(
      {},
      makeProposal({
        blast_radius: dangerous({
          resources_destroyed: 2,
          environments: ['prod', 'staging', 'dev'],
          estimated_cost_delta_usd: 40,
        }),
      }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveTextContent('2 resources destroyed');
    expect(dialog).toHaveTextContent('+$40.00/mo');
    expect(dialog).toHaveTextContent('3 environments');
    expect(dialog).toHaveTextContent('prod, staging, dev');
  });

  it('lands initial focus on CANCEL — the destructive label never auto-focuses', () => {
    renderCard(
      {},
      makeProposal({ blast_radius: dangerous({ resources_destroyed: 2 }) }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    // ConfirmDialog's open-effect focuses Cancel synchronously; no waitFor needed.
    expect(document.activeElement).toHaveTextContent(/^cancel$/i);
  });

  it('cancelling never fires approve and hands focus back to the trigger', async () => {
    const props = renderCard(
      {},
      makeProposal({ blast_radius: dangerous({ resources_destroyed: 2 }) }),
    );
    const approveButton = screen.getByRole('button', { name: 'Approve' });

    // userEvent (not fireEvent) so focus genuinely lands on the trigger — that
    // is what ConfirmDialog captures as the restore target on close.
    await userEvent.click(approveButton);
    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument());
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(props.onApprove).not.toHaveBeenCalled();
    await waitFor(() => expect(document.activeElement).toBe(approveButton));
  });

  it('Escape dismisses the confirmation without ever approving', async () => {
    const props = renderCard(
      {},
      makeProposal({ blast_radius: dangerous({ resources_destroyed: 2 }) }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument());
    await userEvent.keyboard('{Escape}');

    expect(props.onApprove).not.toHaveBeenCalled();
  });

  it('routes the diff modal Approve through the same confirmation', () => {
    const props = renderCard(
      {},
      makeProposal({ blast_radius: dangerous({ resources_destroyed: 3 }) }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'View proposed diff' }));
    const modal = screen.getByRole('dialog', { name: 'Remediation proposal' });
    fireEvent.click(within(modal).getByRole('button', { name: 'Approve' }));

    // The approve did NOT fire; the safety dialog stacked ABOVE the diff modal.
    expect(props.onApprove).not.toHaveBeenCalled();
    const confirm = screen.getByRole('button', { name: 'Apply changes' });
    expect(confirm).toBeInTheDocument();

    fireEvent.click(confirm);
    expect(props.onApprove).toHaveBeenCalledTimes(1);
  });

  it('a failed gate still hard-blocks approval before any dialog can appear', () => {
    const props = renderCard(
      { currentUserRole: 'owner' },
      makeProposal({
        gates: [gate('g1', 'pass'), gate('g2', 'fail', ['public ingress opened'])],
        blast_radius: dangerous({ resources_destroyed: 4 }),
      }),
    );

    expect(screen.getByRole('alert')).toHaveTextContent('Approval blocked — 1 gate(s) failed.');
    const approve = screen.getByRole('button', { name: 'Approve' });
    expect(approve).toBeDisabled();
    fireEvent.click(approve);
    expect(props.onApprove).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('an outside-window dangerous proposal stays disabled without an emergency approver', () => {
    const props = renderCard(
      { now: SAT_10, isEmergencyApprover: false },
      makeProposal({
        change_windows: BUSINESS_WINDOWS,
        blast_radius: dangerous({ resources_destroyed: 1 }),
      }),
    );

    expect(screen.getByRole('button', { name: 'Approve' })).toBeDisabled();
    expect(props.onApprove).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('the emergency approver still gets the confirmation for a dangerous blast', () => {
    const props = renderCard(
      { now: SAT_10, isEmergencyApprover: true },
      makeProposal({
        change_windows: BUSINESS_WINDOWS,
        blast_radius: dangerous({ resources_destroyed: 1 }),
      }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    expect(props.onApprove).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toBeInTheDocument();
  });
});
