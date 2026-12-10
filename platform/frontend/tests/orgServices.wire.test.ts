// SPDX-License-Identifier: MPL-2.0
/**
 * F8.6 — wire contract of the two new clients.
 *
 * The page suites mock these services, so nothing else would notice a wrong
 * verb, a mistyped path or a body the FastAPI models refuse. Pinned here:
 * the URL each call hits, the method, the JSON shape, and — the part users
 * actually read — that a refusal surfaces the SERVER'S sentence and its
 * reference code instead of `response.statusText`.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { invitationService } from '../services/invitationService';
import { orgService } from '../services/orgService';
import { ApiRequestError } from '../services/authHeaders';

interface RecordedCall {
  url: string;
  init: RequestInit | undefined;
}

let calls: RecordedCall[] = [];

const respond = (status: number, body: unknown): Response =>
  ({
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : `HTTP ${status}`,
    json: async () => body,
    clone() {
      return this;
    },
  }) as unknown as Response;

const installResponder = (handler: (call: RecordedCall) => Response) => {
  calls = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      const call: RecordedCall = { url, init };
      calls.push(call);
      return handler(call);
    }),
  );
};

const REFUSAL = {
  detail: {
    error: 'FORBIDDEN',
    message: "Your role (member) may not carry out the destructive action 'org:invite-revoke' - admin or higher is required.",
    code: 'INSUFFICIENT_PERMISSIONS',
  },
};

beforeEach(() => {
  localStorage.setItem('iacgenie_token', 'test-token');
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('orgService', () => {
  it('lists the caller’s organizations and unwraps the page envelope', async () => {
    installResponder(() =>
      respond(200, { items: [{ id: 'org-1', name: 'Acme', role: 'owner' }], total: 1, limit: 200, offset: 0 }),
    );

    const page = await orgService.listOrganizations();

    expect(calls[0]?.url).toBe('/api/orgs?limit=200');
    expect(calls[0]?.init?.method).toBeUndefined();
    expect(page.items[0]?.name).toBe('Acme');
    expect(page.total).toBe(1);
  });

  it('creates an organization with a JSON body', async () => {
    installResponder(() => respond(201, { id: 'org-2', name: 'Globex', role: 'owner' }));

    await orgService.createOrganization({ name: 'Globex' });

    expect(calls[0]?.url).toBe('/api/orgs');
    expect(calls[0]?.init?.method).toBe('POST');
    expect(JSON.parse(String(calls[0]?.init?.body))).toEqual({ name: 'Globex' });
  });

  it('changes a member role with PATCH and escapes both path segments', async () => {
    installResponder(() => respond(200, { user_id: 'u/1', role: 'admin' }));

    await orgService.updateMemberRole('org 1', 'u/1', 'admin');

    expect(calls[0]?.url).toBe('/api/orgs/org%201/members/u%2F1');
    expect(calls[0]?.init?.method).toBe('PATCH');
    expect(JSON.parse(String(calls[0]?.init?.body))).toEqual({ role: 'admin' });
  });

  it('narrows the override listing to the active project', async () => {
    installResponder(() => respond(200, { items: [], total: 0, limit: 200, offset: 0 }));

    await orgService.listOverrides('org-1', 'proj-1');

    expect(calls[0]?.url).toBe('/api/orgs/org-1/overrides?limit=200&project_id=proj-1');
  });

  it('throws the server sentence and code on a refusal', async () => {
    installResponder(() => respond(403, REFUSAL));

    await expect(orgService.removeMember('org-1', 'u-1')).rejects.toMatchObject({
      name: 'ApiRequestError',
      status: 403,
      code: 'INSUFFICIENT_PERMISSIONS',
      message: REFUSAL.detail.message,
    });
  });
});

describe('invitationService', () => {
  it('reads pending invitations of the selected org', async () => {
    installResponder(() => respond(200, { items: [{ id: 'inv-1', email: 'a@b.test', role: 'member' }] }));

    const rows = await invitationService.listPendingInvitations('org-1');

    expect(calls[0]?.url).toBe('/api/orgs/org-1/invitations');
    expect(rows[0]?.id).toBe('inv-1');
  });

  it('issues an invitation carrying the project it opens the door to', async () => {
    installResponder(() => respond(201, { id: 'inv-2', email: 'a@b.test', role: 'viewer', email_sent: false }));

    const issued = await invitationService.createInvitation('org-1', {
      email: 'a@b.test',
      role: 'viewer',
      projectId: 'proj-1',
    });

    expect(calls[0]?.init?.method).toBe('POST');
    expect(JSON.parse(String(calls[0]?.init?.body))).toEqual({
      email: 'a@b.test',
      role: 'viewer',
      project_id: 'proj-1',
    });
    // Delivery is reported, never assumed.
    expect(issued.email_sent).toBe(false);
  });

  it('resends by re-issuing the same address and role', async () => {
    installResponder(() => respond(201, { id: 'inv-3', email: 'a@b.test', role: 'member' }));

    await invitationService.resendInvitation('org-1', { email: 'a@b.test', role: 'member' });

    expect(calls[0]?.url).toBe('/api/orgs/org-1/invitations');
    expect(calls[0]?.init?.method).toBe('POST');
    expect(JSON.parse(String(calls[0]?.init?.body))).toMatchObject({ email: 'a@b.test', role: 'member' });
  });

  it('passes a duplicate-pending refusal through untouched', async () => {
    installResponder(() =>
      respond(409, {
        detail: {
          message: 'A pending invitation for a@b.test already exists - revoke it before issuing a new one.',
          code: 'INVITATION_ALREADY_PENDING',
        },
      }),
    );

    let caught: unknown;
    try {
      await invitationService.resendInvitation('org-1', { email: 'a@b.test', role: 'member' });
    } catch (thrown: unknown) {
      caught = thrown;
    }

    expect(caught).toBeInstanceOf(ApiRequestError);
    expect((caught as ApiRequestError).code).toBe('INVITATION_ALREADY_PENDING');
    expect((caught as ApiRequestError).message).toContain('revoke it before issuing a new one');
  });

  it('revokes with DELETE and redeems a token with POST /accept', async () => {
    installResponder(() => respond(200, { org_id: 'org-1', role: 'member' }));

    await invitationService.revokeInvitation('org-1', 'inv-1');
    await invitationService.acceptInvitation('tok/en');

    expect(calls[0]?.url).toBe('/api/orgs/org-1/invitations/inv-1');
    expect(calls[0]?.init?.method).toBe('DELETE');
    expect(calls[1]?.url).toBe('/api/invitations/tok%2Fen/accept');
    expect(calls[1]?.init?.method).toBe('POST');
  });

  it('keeps the fallback sentence when the failure body is not the API envelope', async () => {
    installResponder(() => respond(502, '<html>bad gateway</html>' as unknown as Record<string, never>));

    await expect(invitationService.listPendingInvitations('org-1')).rejects.toThrow(
      'Failed to fetch invitations',
    );
  });
});
