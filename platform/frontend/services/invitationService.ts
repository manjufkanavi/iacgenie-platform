// SPDX-License-Identifier: MPL-2.0
/**
 * invitationService — the invite lifecycle client (F8.5 API, F8.6 surface).
 *
 *   GET    /api/orgs/{org}/invitations                 pending invites (admin+)
 *   POST   /api/orgs/{org}/invitations                 issue invite + email (admin+)
 *   DELETE /api/orgs/{org}/invitations/{id}            revoke pending invite (admin+)
 *   POST   /api/invitations/{token}/accept             redeem a token
 *
 * WHAT THE SERVER DOES WITH A TOKEN
 * ---------------------------------
 * Tokens are generated server-side (`secrets.token_urlsafe(32)`), mailed once
 * and NEVER stored or echoed: only the SHA-256 hash persists. Consequently the
 * list endpoint cannot hand a link back to the UI — "resend" is the only way to
 * reach a mailbox again, and it necessarily goes through the ISSUE endpoint.
 *
 * THERE IS NO RESEND VERB, AND THAT IS LOAD-BEARING
 * -------------------------------------------------
 * F8.5 models one live invite per address: issuing a second pending invite for
 * the same email is a 409 `INVITATION_ALREADY_PENDING` telling the caller to
 * revoke first (rather than quietly replacing the row and confusing whoever
 * holds the older link). `resendInvitation` therefore re-issues and lets that
 * answer through verbatim — a refusal the user can act on beats a fake success
 * toast (§U0.4). Revoke-then-reissue is deliberately NOT performed here: it
 * would burn the audit trail of the original issuance to satisfy a button.
 */

import { getAuthHeaders, readApiError, retryWithFreshToken } from './authHeaders';

/** Pending invitation row (`routers/orgs.py::_invitation_view`). */
export interface Invitation {
  id: string;
  email: string;
  role: string;
  project_id?: string | null;
  /** Always `pending` — consumed/revoked rows are filtered out server-side. */
  status?: 'pending';
  invited_by?: string | null;
  expires_at?: string | null;
  created_at?: string | null;
  /** Present on creation only: did the mail transport actually deliver? */
  email_sent?: boolean;
}

/** Result of redeeming a token (`accept_invitation`). */
export interface AcceptedInvitation {
  org_id: string;
  org_name?: string | null;
  role?: string | null;
  user_id?: string;
}

export const invitationService = {
  /** Pending invitations of an org (admin+; expired rows are dropped upstream). */
  async listPendingInvitations(orgId: string): Promise<Invitation[]> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(
      `/api/orgs/${encodeURIComponent(orgId)}/invitations`,
      { headers },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to fetch invitations');
    const body = (await response.json()) as { items?: Invitation[] } | null;
    return Array.isArray(body?.items) ? (body!.items as Invitation[]) : [];
  },

  /** Issue a 7-day single-use invitation and email the accept link (admin+). */
  async createInvitation(
    orgId: string,
    data: { email: string; role: string; projectId?: string | null },
  ): Promise<Invitation> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(
      `/api/orgs/${encodeURIComponent(orgId)}/invitations`,
      {
        method: 'POST',
        headers: { ...headers, 'Content-Type': 'application/json' },
        body: JSON.stringify({
          email: data.email,
          role: data.role,
          project_id: data.projectId ?? null,
        }),
      },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to send invitation');
    return (await response.json()) as Invitation;
  },

  /**
   * Re-deliver an outstanding invitation by re-issuing it.
   *
   * Throws the server's own refusal when a pending invite already blocks the
   * re-issue (409 `INVITATION_ALREADY_PENDING`) — see the module docstring.
   */
  async resendInvitation(
    orgId: string,
    invitation: Pick<Invitation, 'email' | 'role'>,
  ): Promise<Invitation> {
    return invitationService.createInvitation(orgId, {
      email: invitation.email,
      role: invitation.role,
    });
  },

  /** Revoke a pending invitation (admin+, destructive — stops a live credential). */
  async revokeInvitation(orgId: string, invitationId: string): Promise<void> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(
      `/api/orgs/${encodeURIComponent(orgId)}/invitations/${encodeURIComponent(invitationId)}`,
      { method: 'DELETE', headers },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to revoke invitation');
  },

  /** Redeem an emailed token; joins the caller to the invitation's org. */
  async acceptInvitation(token: string): Promise<AcceptedInvitation> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(
      `/api/invitations/${encodeURIComponent(token)}/accept`,
      { method: 'POST', headers },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to accept invitation');
    return (await response.json()) as AcceptedInvitation;
  },
};

export default invitationService;
