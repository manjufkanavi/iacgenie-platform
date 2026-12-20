// SPDX-License-Identifier: MPL-2.0
/**
 * P2c — RemediationProposalCard `draft_error` rendering (ADDITIVE suite).
 *
 * A drafting refusal must render ONE red alert ("Draft error — <server wording>")
 * above the footer while every other control behaves as before; a proposal
 * WITHOUT draft_error must render no such alert (regression guard).
 * Harness copied from tests/RemediationProposalCard.test.tsx.
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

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
import type { RemediationProposal } from '../services/remediationService';

const makeProposal = (overrides: Partial<RemediationProposal> = {}): RemediationProposal => ({
  id: 'prop-sec-9',
  project_id: 'proj-7',
  drift_event_id: null,
  status: 'drafted',
  title: 'Close CKV_AWS_20',
  summary: 'Set the S3 bucket ACL to private.',
  diff_files: [],
  impacted_resources: [],
  gates: [],
  blast_radius: null,
  rollback_plan: null,
  change_windows: null,
  emergency_roles: [],
  created_by_agent: 'security-fix-agent',
  created_at: '2026-12-08T17:00:00Z',
  approved_by: null,
  approved_at: null,
  window_ok: null,
  ...overrides,
});

const renderCard = (proposal: RemediationProposal) => {
  const props: RemediationProposalCardProps = {
    proposal,
    error: null,
    currentUserRole: 'admin',
    isEmergencyApprover: false,
    busy: null,
    onApprove: vi.fn(),
    onReject: vi.fn(),
    onRollback: vi.fn(),
  };
  render(<RemediationProposalCard {...props} />);
};

describe('RemediationProposalCard — draft_error', () => {
  it('renders a role="alert" carrying the server wording when draft_error is set', () => {
    renderCard(
      makeProposal({
        created_by_agent: 'security-fix-agent',
        draft_error: 'suppression_violation: model proposed ignoring CKV_AWS_20',
      })
    );

    const alert = screen.getByRole('alert');
    expect(alert.textContent).toContain('Draft error');
    expect(alert.textContent).toContain(
      'suppression_violation: model proposed ignoring CKV_AWS_20'
    );
  });

  it('renders NO draft-error alert when draft_error is absent (regression guard)', () => {
    renderCard(makeProposal({ created_by_agent: 'security-fix-agent' }));
    expect(screen.queryByText(/Draft error/)).not.toBeInTheDocument();
  });

  it('a drafted security proposal keeps its title and decision controls', () => {
    renderCard(makeProposal());

    expect(screen.getByText('Close CKV_AWS_20')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Reject' })).toBeInTheDocument();
  });
});
