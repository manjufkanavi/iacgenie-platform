// SPDX-License-Identifier: MPL-2.0
/**
 * orgService — the dashboard's client for the F8.5 organisation surface.
 *
 * ENDPOINTS (see `platform/backend/routers/orgs.py`)
 * --------------------------------------------------
 *   GET    /api/orgs                                  my organisations
 *   POST   /api/orgs                                  create (caller becomes owner)
 *   GET    /api/orgs/{org}/members                    roster
 *   PATCH  /api/orgs/{org}/members/{uid}              role change (admin+)
 *   DELETE /api/orgs/{org}/members/{uid}              remove member / self-leave
 *   GET    /api/orgs/{org}/overrides                  per-project role overrides (admin+)
 *   PUT    /api/orgs/{org}/overrides/{uid}/{project}  grant/replace override (admin+)
 *   DELETE /api/orgs/{org}/overrides/{uid}/{project}  withdraw override (admin+)
 *
 * WHY THESE LOOK LIKE teamMemberService
 * -------------------------------------
 * Same plumbing on purpose: `getAuthHeaders()` for the bearer token,
 * `retryWithFreshToken()` so an expired access token refreshes ONCE instead of
 * bouncing the user to /signin mid-click, and a thrown `ApiRequestError`
 * carrying the server's own sentence + reference code (§8) so no screen has to
 * invent a failure story.
 *
 * PAGINATION
 * ----------
 * Every listing answers `{items,total,limit,offset}`. Callers here want the
 * whole roster for one org, so the page ceiling the API publishes
 * (`PAGE_SIZE_MAX = 200`) is requested once; `total` is returned alongside so a
 * future "showing 200 of 640" footnote stays possible instead of lying.
 */

import { getAuthHeaders, readApiError, retryWithFreshToken } from './authHeaders';

/** Server-published listing ceiling (`routers/orgs.py::PAGE_SIZE_MAX`). */
export const ORG_PAGE_SIZE_MAX = 200;

/** One organisation row (`_org_view`), enriched with the caller's membership. */
export interface Organization {
  id: string;
  name: string;
  slug?: string | null;
  plan?: string | null;
  created_at?: string | null;
  /** Caller's role IN this org — absent when the row is not theirs. */
  role?: string | null;
}

/** One roster row (`_member_view`). */
export interface OrgMember {
  user_id: string;
  email?: string | null;
  name?: string | null;
  role: string;
  joined_at?: string | null;
}

/** One per-project role override (`_override_view`). */
export interface RoleOverride {
  user_id: string;
  user_email?: string | null;
  project_id: string;
  role: string;
  granted_by?: string | null;
  created_at?: string | null;
}

/** Paginated envelope shared by every listing endpoint. */
export interface OrgPage<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}

const jsonHeaders = (): Record<string, string> => ({
  ...getAuthHeaders(),
  'Content-Type': 'application/json',
});

async function readPage<T>(response: Response, fallback: string): Promise<OrgPage<T>> {
  if (!response.ok) throw await readApiError(response, fallback);
  const body = (await response.json()) as Partial<OrgPage<T>> | null;
  const items = Array.isArray(body?.items) ? (body!.items as T[]) : [];
  return {
    items,
    total: typeof body?.total === 'number' ? body.total : items.length,
    limit: typeof body?.limit === 'number' ? body.limit : items.length,
    offset: typeof body?.offset === 'number' ? body.offset : 0,
  };
}

export const orgService = {
  /** Organisations the caller belongs to — powers the org switcher. */
  async listOrganizations(): Promise<OrgPage<Organization>> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(
      `/api/orgs?limit=${ORG_PAGE_SIZE_MAX}`,
      { headers },
      () => getAuthHeaders(),
    );
    return readPage<Organization>(response, 'Failed to fetch organizations');
  },

  /** Create an organisation; the caller becomes its owner. */
  async createOrganization(data: { name: string; slug?: string }): Promise<Organization> {
    const response = await retryWithFreshToken(
      `/api/orgs`,
      {
        method: 'POST',
        headers: jsonHeaders(),
        body: JSON.stringify(data),
      },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to create organization');
    return (await response.json()) as Organization;
  },

  /** Member roster of one org (every member may read it). */
  async listMembers(orgId: string): Promise<OrgPage<OrgMember>> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(
      `/api/orgs/${encodeURIComponent(orgId)}/members?limit=${ORG_PAGE_SIZE_MAX}`,
      { headers },
      () => getAuthHeaders(),
    );
    return readPage<OrgMember>(response, 'Failed to fetch organization members');
  },

  /** Change a member's org role (admin+). `owner` is not assignable here. */
  async updateMemberRole(orgId: string, userId: string, role: string): Promise<OrgMember> {
    const response = await retryWithFreshToken(
      `/api/orgs/${encodeURIComponent(orgId)}/members/${encodeURIComponent(userId)}`,
      {
        method: 'PATCH',
        headers: jsonHeaders(),
        body: JSON.stringify({ role }),
      },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to update member role');
    return (await response.json()) as OrgMember;
  },

  /** Remove somebody from the org — or leave it yourself (server picks the ability). */
  async removeMember(orgId: string, userId: string): Promise<void> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(
      `/api/orgs/${encodeURIComponent(orgId)}/members/${encodeURIComponent(userId)}`,
      { method: 'DELETE', headers },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to remove member');
  },

  /** Per-project role overrides of an org (admin+); narrows when `projectId` given. */
  async listOverrides(orgId: string, projectId?: string | null): Promise<OrgPage<RoleOverride>> {
    const headers = getAuthHeaders();
    const narrow = projectId ? `&project_id=${encodeURIComponent(projectId)}` : '';
    const response = await retryWithFreshToken(
      `/api/orgs/${encodeURIComponent(orgId)}/overrides?limit=${ORG_PAGE_SIZE_MAX}${narrow}`,
      { headers },
      () => getAuthHeaders(),
    );
    return readPage<RoleOverride>(response, 'Failed to fetch role overrides');
  },

  /** Grant/replace a per-project override (admin+). */
  async setOverride(orgId: string, userId: string, projectId: string, role: string): Promise<RoleOverride> {
    const response = await retryWithFreshToken(
      `/api/orgs/${encodeURIComponent(orgId)}/overrides/${encodeURIComponent(userId)}/${encodeURIComponent(projectId)}`,
      {
        method: 'PUT',
        headers: jsonHeaders(),
        body: JSON.stringify({ role }),
      },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to grant role override');
    return (await response.json()) as RoleOverride;
  },

  /** Withdraw a per-project override (admin+). */
  async clearOverride(orgId: string, userId: string, projectId: string): Promise<void> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(
      `/api/orgs/${encodeURIComponent(orgId)}/overrides/${encodeURIComponent(userId)}/${encodeURIComponent(projectId)}`,
      { method: 'DELETE', headers },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to withdraw role override');
  },
};

export default orgService;
