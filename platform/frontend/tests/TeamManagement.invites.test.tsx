// SPDX-License-Identifier: MPL-2.0
/**
 * F8.6 — the Members page grows an ORGANIZATION half.
 *
 * Invitations and role overrides live in the tenant (F8.5), not in the project,
 * so this suite pins the wiring between three things that used to be blind to
 * each other: the org switcher's selection, the F8.4 abilities answer, and the
 * controls drawn on the page.
 *
 * The recurring question is never "did the button fire" but "what does the user
 * learn": a refused action produces a sentence (§U0.4), a load failure produces
 * the server's own words, and a caller who may not manage people triggers NO
 * doomed request at all.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

import TeamManagementPage from '../pages/TeamManagementPage';
import { useAppStore } from '../store/useAppStore';
import { teamMemberService } from '../services/teamMemberService';
import { invitationService, type Invitation } from '../services/invitationService';
import { orgService } from '../services/orgService';
import { PERMISSION_HINTS } from '../constants/roles';

const { abilities } = vi.hoisted(() => ({ abilities: { verdicts: {} as Record<string, boolean> } }));

vi.mock('../hooks/useAbilities', () => ({
  useAbilities: () => ({
    // Undeclared actions stay ALLOWED, mirroring the hook's optimism when the
    // endpoint cannot answer; declared ones obey the table below.
    can: (action: string) => (action in abilities.verdicts ? abilities.verdicts[action] : true),
    isDestructive: () => false,
    role: 'admin',
    source: 'server',
    overrides: [],
    loading: false,
    error: null,
    refresh: async () => undefined,
  }),
}));

vi.mock('react-hot-toast', () => {
  const toastFn = Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() });
  return { default: toastFn, toast: toastFn };
});
vi.mock('../services/teamMemberService', () => ({
  teamMemberService: {
    listTeamMembers: vi.fn(),
    inviteTeamMember: vi.fn(),
    updateTeamMember: vi.fn(),
    removeTeamMember: vi.fn(),
  },
}));
vi.mock('../services/invitationService', () => ({
  invitationService: {
    listPendingInvitations: vi.fn(),
    createInvitation: vi.fn(),
    resendInvitation: vi.fn(),
    revokeInvitation: vi.fn(),
    acceptInvitation: vi.fn(),
  },
}));
vi.mock('../services/orgService', () => ({
  orgService: { listOverrides: vi.fn() },
}));

const PROJECT = { id: 'proj-1', name: 'Payments Platform', description: '' };
const ORG = { id: 'org-acme', name: 'Acme Corp', slug: 'acme', role: 'owner' };

const MEMBER = {
  id: 'tm-1',
  email: 'ada@acme.test',
  name: 'Ada Lovelace',
  role: 'admin',
  status: 'active',
  joinedAt: '2026-01-05T00:00:00.000Z',
};

const PENDING: Invitation = {
  id: 'inv-1',
  email: 'grace@acme.test',
  role: 'member',
  project_id: 'proj-1',
  status: 'pending',
  invited_by: 'ada@acme.test',
  expires_at: '2026-12-20T00:00:00.000Z',
  created_at: '2026-12-13T00:00:00.000Z',
};

const setUserRole = (role: string) =>
  useAppStore.setState({
    user: { name: 'Ada', email: 'ada@acme.test', avatarUrl: '', roles: { global: role, projects: { 'proj-1': role } } },
  });

const renderPage = () =>
  render(
    <MemoryRouter initialEntries={['/team-members']}>
      <TeamManagementPage />
    </MemoryRouter>,
  );

const invitationsCard = () => screen.getByTestId('invitations-card');

beforeEach(() => {
  vi.clearAllMocks();
  abilities.verdicts = {};
  localStorage.clear();
  useAppStore.setState({
    currentProject: PROJECT,
    projects: [PROJECT],
    orgs: [ORG],
    currentOrg: ORG,
    user: null,
  });
  setUserRole('admin');
  (teamMemberService.listTeamMembers as any).mockResolvedValue([MEMBER]);
  (invitationService.listPendingInvitations as any).mockResolvedValue([PENDING]);
  (invitationService.createInvitation as any).mockResolvedValue({ ...PENDING, email_sent: true });
  (invitationService.resendInvitation as any).mockResolvedValue({ ...PENDING, email_sent: true });
  (invitationService.revokeInvitation as any).mockResolvedValue(undefined);
  (orgService.listOverrides as any).mockResolvedValue({ items: [], total: 0, limit: 200, offset: 0 });
});

describe('pending invitations for the selected organization', () => {
  it('lists them with the role they confer and their expiry', async () => {
    renderPage();

    const card = await screen.findByTestId('invitations-card');
    await waitFor(() => expect(within(card).getByTestId('invitation-row-inv-1')).toBeInTheDocument());
    expect(within(card).getByText('grace@acme.test')).toBeInTheDocument();
    expect(within(card).getByText('Member')).toBeInTheDocument();
    expect(within(card).getByText(/Expires/)).toBeInTheDocument();
    expect(invitationService.listPendingInvitations).toHaveBeenCalledWith('org-acme');
  });

  it('names the organization the invites belong to', async () => {
    renderPage();
    await screen.findByTestId('invitation-row-inv-1');
    expect(invitationsCard()).toHaveTextContent('Acme Corp');
  });

  it('resends by re-issuing through the org endpoint, then reloads the list', async () => {
    renderPage();
    await screen.findByTestId('invitation-resend-inv-1');

    fireEvent.click(screen.getByTestId('invitation-resend-inv-1'));

    await waitFor(() =>
      expect(invitationService.resendInvitation).toHaveBeenCalledWith(
        'org-acme',
        expect.objectContaining({ email: 'grace@acme.test', role: 'member' }),
      ),
    );
    await waitFor(() => expect(invitationService.listPendingInvitations).toHaveBeenCalledTimes(2));
  });

  it('revokes the outstanding credential and reloads the list', async () => {
    renderPage();
    await screen.findByTestId('invitation-revoke-inv-1');

    fireEvent.click(screen.getByTestId('invitation-revoke-inv-1'));

    await waitFor(() => expect(invitationService.revokeInvitation).toHaveBeenCalledWith('org-acme', 'inv-1'));
    await waitFor(() => expect(invitationService.listPendingInvitations).toHaveBeenCalledTimes(2));
  });

  it('relays a server refusal verbatim instead of claiming success', async () => {
    const { toast } = await import('react-hot-toast');
    (invitationService.resendInvitation as any).mockRejectedValue(
      new Error('A pending invitation for grace@acme.test already exists - revoke it before issuing a new one.'),
    );
    renderPage();
    await screen.findByTestId('invitation-resend-inv-1');

    fireEvent.click(screen.getByTestId('invitation-resend-inv-1'));

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        'A pending invitation for grace@acme.test already exists - revoke it before issuing a new one.',
      ),
    );
    expect(toast.success).not.toHaveBeenCalled();
  });

  it('states a failed invite load rather than showing an empty list', async () => {
    (invitationService.listPendingInvitations as any).mockRejectedValue(new Error('Insufficient permissions'));
    renderPage();

    const card = await screen.findByTestId('invitations-card');
    await waitFor(() => expect(within(card).getByTestId('invitations-error')).toHaveTextContent('Insufficient permissions'));
  });

  it('says "no pending invitations" when the roster really is empty', async () => {
    (invitationService.listPendingInvitations as any).mockResolvedValue([]);
    renderPage();

    const card = await screen.findByTestId('invitations-card');
    await waitFor(() => expect(within(card).getByTestId('invitations-empty')).toBeInTheDocument());
  });
});

describe('permission-aware rendering', () => {
  it('asks nobody when the caller\'s role already says no', async () => {
    setUserRole('viewer');
    renderPage();

    const card = await screen.findByTestId('invitations-card');
    await waitFor(() => expect(within(card).getByTestId('invitations-viewer-note')).toBeInTheDocument());
    expect(within(card).getByTestId('invitations-viewer-note')).toHaveTextContent(PERMISSION_HINTS.manageTeam);
    // The destructive control is annotated too, never silently gone.
    expect(screen.getByTestId('remove-hidden-tm-1')).toBeInTheDocument();
    expect(invitationService.listPendingInvitations).not.toHaveBeenCalled();
    expect(orgService.listOverrides).not.toHaveBeenCalled();
  });

  it('hides the revoke control when the abilities endpoint refuses it', async () => {
    abilities.verdicts = { 'org:invite-revoke': false };
    renderPage();

    const card = await screen.findByTestId('invitations-card');
    await waitFor(() => expect(within(card).getByTestId('invitation-revoke-hidden-inv-1')).toBeInTheDocument());
    expect(screen.queryByTestId('invitation-revoke-inv-1')).not.toBeInTheDocument();
    // Resending is not destructive, so it stays available.
    expect(screen.getByTestId('invitation-resend-inv-1')).toBeInTheDocument();
  });

  it('announces an ability downgrade instead of letting controls vanish', async () => {
    abilities.verdicts = { 'member:invite': false };
    renderPage();

    const card = await screen.findByTestId('invitations-card');
    await screen.findByTestId('invitation-row-inv-1');
    expect(within(card).getByTestId('invitations-invite-denied')).toBeInTheDocument();
    expect(within(card).getByTestId('permission-denied-action')).toHaveTextContent('member:invite');
    // Listed, but inert: the user learns the feature exists and who unlocks it.
    expect(screen.getByTestId('invitation-resend-inv-1')).toBeDisabled();
  });

  it('drops the destructive Remove control when member:remove is refused', async () => {
    abilities.verdicts = { 'member:remove': false };
    renderPage();

    await screen.findByText('ada@acme.test');
    expect(screen.queryByRole('button', { name: 'Remove' })).not.toBeInTheDocument();
    // Irreversible action, server-refused: say so rather than leaving a hole.
    const denied = screen.getAllByTestId('permission-denied');
    expect(denied.some((node) => within(node).getByTestId('permission-denied-action').textContent === 'member:remove'))
      .toBe(true);
  });

  it('keeps Remove for an organizer', async () => {
    renderPage();
    await screen.findByText('ada@acme.test');
    expect(screen.getByRole('button', { name: 'Remove' })).toBeInTheDocument();
  });
});

describe('role overrides from the overrides endpoint', () => {
  it('badges a member whose project role differs from the org role', async () => {
    (orgService.listOverrides as any).mockResolvedValue({
      items: [
        { user_id: 'tm-1', user_email: 'ada@acme.test', project_id: 'proj-1', role: 'viewer', granted_by: 'org-acme' },
      ],
      total: 1,
      limit: 200,
      offset: 0,
    });
    renderPage();

    await screen.findByText('ada@acme.test');
    const badge = await screen.findByTestId('role-override-badge-tm-1');
    expect(badge).toHaveTextContent('Override');
    expect(badge).toHaveTextContent('Viewer');
    expect(orgService.listOverrides).toHaveBeenCalledWith('org-acme', 'proj-1');
  });

  it('reports an override load failure instead of implying "no overrides"', async () => {
    (orgService.listOverrides as any).mockRejectedValue(new Error('Forbidden'));
    renderPage();

    await screen.findByText('ada@acme.test');
    await waitFor(() => expect(screen.getByTestId('overrides-error')).toHaveTextContent('Forbidden'));
  });
});

describe('tenant selection drives the surface', () => {
  it('explains the missing tenant and fetches nothing when no org is selected', async () => {
    useAppStore.setState({ currentOrg: null, orgs: [] });
    renderPage();

    const card = await screen.findByTestId('invitations-card');
    expect(within(card).getByTestId('invitations-no-org')).toBeInTheDocument();
    expect(invitationService.listPendingInvitations).not.toHaveBeenCalled();
  });

  it('issues new invitations through the org endpoint with the project attached', async () => {
    renderPage();
    await screen.findByText('ada@acme.test');

    fireEvent.click(screen.getByRole('button', { name: /invite member/i }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText(/email address/i), { target: { value: 'linus@acme.test' } });
    fireEvent.change(within(dialog).getByTestId('invite-role-select'), { target: { value: 'viewer' } });
    fireEvent.click(within(dialog).getByRole('button', { name: /send invitation/i }));

    await waitFor(() =>
      expect(invitationService.createInvitation).toHaveBeenCalledWith('org-acme', {
        email: 'linus@acme.test',
        role: 'viewer',
        projectId: 'proj-1',
      }),
    );
    expect(teamMemberService.inviteTeamMember).not.toHaveBeenCalled();
  });
});
