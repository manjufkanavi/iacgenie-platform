// SPDX-License-Identifier: MPL-2.0
/**
 * T4 (kanban t_85105564) — Proposals Inbox page behaviour.
 *
 * Services are hoisted doubles (no fetch, no network) and the abilities probe
 * is mocked (the card has its own suite), so every assertion is about BEHAVIOUR
 * a user can observe:
 *
 *   1. the status chip sends `?status=` to the SERVER (the backend implements it);
 *   2. loading / error-with-retry / empty are three DIFFERENT pictures;
 *   3. clicking a row fetches the detail and mounts the real RemediationProposalCard;
 *   4. approving calls the service and POLLS the lifecycle until it lands;
 *   5. rolling back an applied proposal calls the service and toasts the answer;
 *   6. a failed action shows the SERVER'S words — never a fake success.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import toast from 'react-hot-toast';

import ProposalsInboxPage from '../pages/ProposalsInboxPage';
import type { RemediationProposal } from '../services/remediationService';

const svc = vi.hoisted(() => ({
  listProposals: vi.fn(),
  getProposal: vi.fn(),
  approveProposal: vi.fn(),
  rejectProposal: vi.fn(),
  rollbackProposal: vi.fn(),
}));

vi.mock('../services/remediationService', () => ({
  __esModule: true,
  listProposals: (...args: unknown[]) => svc.listProposals(...args),
  getProposal: (...args: unknown[]) => svc.getProposal(...args),
  approveProposal: (...args: unknown[]) => svc.approveProposal(...args),
  rejectProposal: (...args: unknown[]) => svc.rejectProposal(...args),
  rollbackProposal: (...args: unknown[]) => svc.rollbackProposal(...args),
}));

// The toast must be CALLABLE (poll-timeout notice) and carry success/error.
vi.mock('react-hot-toast', () => {
  const fn = Object.assign((message: string) => message, {
    success: vi.fn(),
    error: vi.fn(),
  });
  return { __esModule: true, default: fn };
});

// Signed-in admin: the store shape the page reads identity from.
vi.mock('../store/useAppStore', () => ({
  __esModule: true,
  useAppStore: (selector: (state: Record<string, unknown>) => unknown) =>
    selector({ user: { roles: { global: 'admin', projects: {} } } }),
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

// Monaco never boots in unit tests; the diff modal only has to EXIST.
vi.mock('../pipeline/MonacoDiffPreview', () => ({
  __esModule: true,
  default: () => <div data-testid="monaco-diff-stub" />,
}));

const ALL_GATES = (['g1', 'g2', 'g3', 'g4', 'critique'] as const).map((gate) => ({
  gate,
  verdict: 'pass' as const,
  reasons: [],
  ran_at: '2026-03-01T11:00:00+00:00',
}));

const PROPOSAL: RemediationProposal = {
  id: 'prop-42',
  project_id: 'proj-7',
  drift_event_id: 'drift-99',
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

const renderPage = (initialPath = '/proposals-inbox') =>
  render(
    <MemoryRouter initialEntries={[initialPath]}>
      <ProposalsInboxPage />
    </MemoryRouter>,
  );

beforeEach(() => {
  svc.listProposals.mockReset();
  svc.getProposal.mockReset();
  svc.approveProposal.mockReset();
  svc.rejectProposal.mockReset();
  svc.rollbackProposal.mockReset();
  (toast.success as ReturnType<typeof vi.fn>).mockClear();
  (toast.error as ReturnType<typeof vi.fn>).mockClear();
  svc.listProposals.mockResolvedValue([PROPOSAL]);
  svc.getProposal.mockResolvedValue(PROPOSAL);
  svc.approveProposal.mockResolvedValue({ item: PROPOSAL, apply_queued: false, decision: {} });
  svc.rejectProposal.mockResolvedValue({ item: PROPOSAL, decision: {} });
  svc.rollbackProposal.mockResolvedValue({ item: PROPOSAL, rollback: {} });
});

describe('ProposalsInboxPage', () => {
  it('issues a filtered fetch when a status chip is clicked', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('proposal-row-prop-42')).toBeInTheDocument());
    expect(svc.listProposals).toHaveBeenLastCalledWith(undefined);

    fireEvent.click(screen.getByTestId('proposal-status-approved'));

    await waitFor(() => expect(svc.listProposals).toHaveBeenCalledWith('approved'));
  });

  it('shows a loading skeleton, an error panel with retry, and an empty message', async () => {
    let failLoad: ((err: Error) => void) | undefined;
    svc.listProposals.mockImplementationOnce(
      () =>
        new Promise<RemediationProposal[]>((_resolve, reject) => {
          failLoad = reject;
        }),
    );
    renderPage();

    // LOADING is its own picture — not an empty inbox.
    expect(screen.getByTestId('proposals-loading-state')).toBeInTheDocument();

    failLoad?.(new Error('REMEDIATION_QUERY_FAILED'));
    await waitFor(() => expect(screen.getByTestId('proposals-error-state')).toBeInTheDocument());
    expect(screen.getByTestId('proposals-error-state')).toHaveTextContent('REMEDIATION_QUERY_FAILED');
    expect(screen.queryByTestId('proposals-empty-state')).not.toBeInTheDocument();

    // Retry re-queries; a genuinely empty answer renders the EMPTY picture.
    svc.listProposals.mockResolvedValue([]);
    fireEvent.click(screen.getByTestId('proposals-retry-button'));
    await waitFor(() => expect(screen.getByTestId('proposals-empty-state')).toBeInTheDocument());
  });

  it('mounts RemediationProposalCard with gates when a row is clicked', async () => {
    renderPage();

    await waitFor(() => expect(screen.getByTestId('proposal-row-prop-42')).toBeInTheDocument());
    expect(screen.queryByTestId('proposals-detail-panel')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('proposal-row-prop-42'));

    await waitFor(() => expect(svc.getProposal).toHaveBeenCalledWith('prop-42'));
    await waitFor(() => expect(screen.getByTestId('proposals-detail-panel')).toBeInTheDocument());
    // The REAL card renders inside the detail pane: title + gate checklist vocabulary.
    const panel = screen.getByTestId('proposals-detail-panel');
    expect(panel).toHaveTextContent('Converge SG ingress to code');
    expect(within(panel).getByText('Policy')).toBeInTheDocument();
  });

  it(
    'approve calls the service and polls the lifecycle until a terminal status',
    async () => {
      // The decision lands but the apply is async: the envelope still says 'drafted',
      // so the page must POLL (2s cadence) until the lifecycle reports 'approved'.
      svc.approveProposal.mockResolvedValue({
        item: { ...PROPOSAL },
        apply_queued: true,
        decision: { approved_by: 'uid-1' },
      });
      renderPage();

      await waitFor(() => expect(screen.getByTestId('proposal-row-prop-42')).toBeInTheDocument());
      fireEvent.click(screen.getByTestId('proposal-row-prop-42'));
      await waitFor(() =>
        expect(screen.getByRole('button', { name: /^approve$/i })).toBeInTheDocument(),
      );

      fireEvent.click(screen.getByRole('button', { name: /^approve$/i }));
      await waitFor(() => expect(svc.approveProposal).toHaveBeenCalledWith('prop-42', undefined));
      expect(toast.success).toHaveBeenCalled();

      // The lifecycle moves on to 'approved' — the next poll tick must find it.
      svc.getProposal.mockResolvedValue({ ...PROPOSAL, status: 'approved' });
      await waitFor(
        () =>
          expect(
            svc.getProposal.mock.calls.filter((call) => call[0] === 'prop-42').length,
          ).toBeGreaterThanOrEqual(2),
        { timeout: 5000 },
      );
      await waitFor(() => expect(screen.getByText('Approved')).toBeInTheDocument());
    },
    15000,
  );

  it('rolls back an applied proposal, toasting the server answer', async () => {
    const APPLIED: RemediationProposal = { ...PROPOSAL, status: 'applied' };
    svc.listProposals.mockResolvedValue([APPLIED]);
    svc.getProposal.mockResolvedValue(APPLIED);
    svc.rollbackProposal.mockResolvedValue({
      item: { ...APPLIED, status: 'rolled_back' },
      rollback: { restored: true },
    });
    renderPage();

    await waitFor(() => expect(screen.getByTestId('proposal-row-prop-42')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('proposal-row-prop-42'));
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^rollback$/i })).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByRole('button', { name: /^rollback$/i }));

    await waitFor(() => expect(svc.rollbackProposal).toHaveBeenCalledWith('prop-42'));
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(expect.stringContaining('Rolled back')),
    );
  });

  it('failed actions show the server error, not a fake success', async () => {
    svc.approveProposal.mockRejectedValue(
      new Error('Only project owners and admins can take remediation decisions.'),
    );
    renderPage();

    await waitFor(() => expect(screen.getByTestId('proposal-row-prop-42')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('proposal-row-prop-42'));
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^approve$/i })).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByRole('button', { name: /^approve$/i }));

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        'Only project owners and admins can take remediation decisions.',
      ),
    );
    expect(toast.success).not.toHaveBeenCalled();
  });
});
