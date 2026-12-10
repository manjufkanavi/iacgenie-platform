// SPDX-License-Identifier: MPL-2.0
/**
 * idpMappingService — client for the F8.7 IdP group → role mapping surface.
 *
 * ENDPOINTS (implemented by `platform/backend/routers/idp_mapping.py`)
 * -------------------------------------------------------------------
 *   GET    /api/idp-mappings                 list mappings (any signed-in user)
 *   POST   /api/idp-mappings                 add / replace a mapping (admin+)
 *   PUT    /api/idp-mappings/{id}            amend role / enabled / note (admin+)
 *   DELETE /api/idp-mappings/{id}            withdraw a mapping (admin+)
 *   GET    /api/idp-mappings/preview         what MY token hints at
 *
 * WHAT THIS DATA IS — AND IS NOT
 * ------------------------------
 * A mapping is a SUGGESTION the platform makes when a token arrives from the
 * identity provider. Organisational membership and per-project overrides in
 * the app DB remain the authorization source of truth and always win, so no
 * screen may present a row here as "this person is an admin". The copy in
 * `settings/IdpGroupMappingPanel.tsx` says exactly that, and this client
 * relays the server's own sentences rather than inventing friendlier ones.
 *
 * FETCH IDIOM: `services/orgService.ts` — `getAuthHeaders()` plus
 * `retryWithFreshToken()` so an expired access token refreshes once instead of
 * throwing the admin back to /signin mid-edit, and `readApiError` surfacing the
 * backend's coded failure (`INVALID_IDP_ROLE`, `IDP_MAPPING_STORE_UNAVAILABLE`, …).
 */

import { getAuthHeaders, readApiError, retryWithFreshToken } from './authHeaders';

/** Canonical roles the server accepts (`services.idp_group_mapping.MAPPABLE_ROLES`). */
export const MAPPABLE_ROLES = ['owner', 'admin', 'member', 'viewer'] as const;
export type MappableRole = (typeof MAPPABLE_ROLES)[number];

/** One mapping row (`routers/idp_mapping.py::_mapping_view`). */
export interface IdpGroupMapping {
  id: string;
  group: string;
  role: string;
  enabled: boolean;
  note?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

/** `GET /api/idp-mappings` envelope. */
export interface IdpMappingListing {
  items: IdpGroupMapping[];
  total: number;
  limit: number;
  offset: number;
  /** Claim names the resolver actually reads — the first thing to check when
   *  "I added the group and nothing happened". */
  consulted_claims: string[];
  mapping_enabled: boolean;
  assignable_roles: string[];
}

/** `GET /api/idp-mappings/preview` — the CALLER's own groups only. */
export interface IdpMappingPreview {
  groups: string[];
  consulted_claims: string[];
  mapping_enabled: boolean;
  suggested_role: string | null;
  matched_group: string | null;
  matched_groups: string[];
}

/** Payload of `POST /api/idp-mappings`. */
export interface IdpMappingDraft {
  group: string;
  role: string;
  enabled?: boolean;
  note?: string | null;
}

/** Fields accepted by `PUT /api/idp-mappings/{id}`. */
export interface IdpMappingPatch {
  role?: string;
  enabled?: boolean;
  note?: string | null;
}

const LIST_LIMIT = 200;

const jsonHeaders = (): Record<string, string> => ({
  ...getAuthHeaders(),
  'Content-Type': 'application/json',
});

export const idpMappingService = {
  /** Every configured mapping (paged server-side; the table is admin-sized). */
  async list(): Promise<IdpMappingListing> {
    const response = await retryWithFreshToken(
      `/api/idp-mappings?limit=${LIST_LIMIT}&include_disabled=true`,
      { headers: getAuthHeaders() },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to load IdP group mappings');
    return (await response.json()) as IdpMappingListing;
  },

  /** Add a mapping, or replace the row for an equivalently-spelled group. */
  async upsert(draft: IdpMappingDraft): Promise<IdpGroupMapping> {
    const response = await retryWithFreshToken(
      '/api/idp-mappings',
      {
        method: 'POST',
        headers: jsonHeaders(),
        body: JSON.stringify({
          group: draft.group,
          role: draft.role,
          enabled: draft.enabled ?? true,
          note: draft.note ?? null,
        }),
      },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to save IdP group mapping');
    return (await response.json()) as IdpGroupMapping;
  },

  /** Amend role / enabled / note of an existing row. */
  async update(mappingId: string, patch: IdpMappingPatch): Promise<IdpGroupMapping> {
    const response = await retryWithFreshToken(
      `/api/idp-mappings/${encodeURIComponent(mappingId)}`,
      {
        method: 'PUT',
        headers: jsonHeaders(),
        body: JSON.stringify(patch),
      },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to update IdP group mapping');
    return (await response.json()) as IdpGroupMapping;
  },

  /** Withdraw a mapping. Anyone already admitted keeps their app-DB role. */
  async remove(mappingId: string): Promise<void> {
    const response = await retryWithFreshToken(
      `/api/idp-mappings/${encodeURIComponent(mappingId)}`,
      { method: 'DELETE', headers: getAuthHeaders() },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to remove IdP group mapping');
  },

  /** Diagnostic: which groups MY token carries and what they would suggest. */
  async previewMine(): Promise<IdpMappingPreview> {
    const response = await retryWithFreshToken(
      '/api/idp-mappings/preview',
      { headers: getAuthHeaders() },
      () => getAuthHeaders(),
    );
    if (!response.ok) throw await readApiError(response, 'Failed to read your IdP group preview');
    return (await response.json()) as IdpMappingPreview;
  },
};

export default idpMappingService;
