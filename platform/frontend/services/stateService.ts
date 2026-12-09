/**
 * Remote-state + encryption service (EVOLUTION-PLAN F2.1/F2.2).
 *
 * Thin, honest wrapper over `/api/state/backends*` (see
 * `platform/backend/routers/state.py`). Conventions copied from `cmService.ts`:
 * `getAuthHeaders()` on every call, JSON parsing, and a thrown
 * `Error(<backend's own words>)` when the backend refuses - the state router
 * answers structured `{detail:{error,error_class}}` envelopes, so surfacing
 * `error` keeps the user-facing sentence the one a human wrote.
 *
 * HOUSE RULE CARRIED OVER FROM THE BACKEND: nothing here reads, caches or
 * displays KEY MATERIAL. OpenBao transit hands out ciphertext work, never
 * plaintext keys, and the rendered HCL is secret-free by construction - so
 * every payload this module returns is safe to log or paste into a ticket.
 */
import { getAuthHeaders } from './authHeaders';

/** One row of `project_state_backends` (migration 025). */
export interface StateBackend {
  project_id: string;
  name: string;
  enabled: boolean;
  bucket: string;
  key_prefix: string;
  /** Live MinIO versioning flag - the precondition for F2.3 restores. */
  versioning: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

/** One row of `project_state_encryption` (migration 026). */
export interface EncryptionRow {
  project_id: string;
  name: string;
  enabled: boolean;
  transit_mount: string;
  key_name: string;
  key_length: number;
  algorithm: string;
  enforced: boolean;
  latest_key_version: number;
  rotated_at?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

/**
 * `GET/PATCH …/encryption` answer: the stored row PLUS a live OpenBao probe.
 * `openbao_reachable:false` means "could not verify" - never "healthy".
 */
export interface EncryptionDescription extends EncryptionRow {
  transit_path: string;
  openbao_reachable: boolean;
  key_exists: boolean;
}

/** Body accepted by `PATCH /api/state/backends/{id}/encryption`. */
export interface EncryptionPatch {
  enabled?: boolean;
  enforced?: boolean;
}

const jsonHeaders = (): Record<string, string> => ({
  ...getAuthHeaders(),
  'Content-Type': 'application/json',
});

/** Pull the backend's authored message out of a FastAPI error envelope. */
const failure = async (response: Response, verb: string): Promise<never> => {
  let detail = '';
  try {
    const body = await response.json();
    const inner = body?.detail;
    detail =
      inner?.error ||
      inner?.message ||
      body?.message ||
      (typeof inner === 'string' ? inner : '');
  } catch {
    detail = '';
  }
  throw new Error(detail || `Failed to ${verb}: ${response.statusText}`);
};

const getJson = async <T>(url: string, verb: string): Promise<T> => {
  const response = await fetch(url, { headers: getAuthHeaders() });
  if (!response.ok) await failure(response, verb);
  return (await response.json()) as T;
};

export const stateService = {
  /** Every project's remote-state configuration (F2.1). */
  async listBackends(): Promise<StateBackend[]> {
    const data = await getJson<{ backends?: StateBackend[] }>(
      '/api/state/backends',
      'load state backends',
    );
    return data.backends || [];
  },

  /** Stored encryption row + live KEK probe for one project. */
  async getEncryption(projectId: string): Promise<EncryptionDescription> {
    return getJson<EncryptionDescription>(
      `/api/state/backends/${encodeURIComponent(projectId)}/encryption`,
      'load the state-encryption status',
    );
  },

  /**
   * Create the transit mount (if missing) and a KEK per project. Omitting the
   * list means EVERY project, which the backend reserves for administrators.
   */
  async provisionEncryption(projectIds?: string[]): Promise<{
    success: boolean;
    mount: string;
    projects: EncryptionRow[];
    count: number;
  }> {
    const response = await fetch('/api/state/backends/encryption/provision', {
      method: 'POST',
      headers: jsonHeaders(),
      // An explicit empty body keeps "every project" intent visible in the wire
      // log instead of relying on an absent payload.
      body: JSON.stringify({ project_ids: projectIds ?? null }),
    });
    if (!response.ok) await failure(response, 'provision state encryption');
    return (await response.json()) as {
      success: boolean;
      mount: string;
      projects: EncryptionRow[];
      count: number;
    };
  },

  /** Flip encryption and/or enforcement; answers the refreshed description. */
  async toggleEncryption(
    projectId: string,
    patch: EncryptionPatch,
  ): Promise<EncryptionDescription> {
    const response = await fetch(
      `/api/state/backends/${encodeURIComponent(projectId)}/encryption`,
      { method: 'PATCH', headers: jsonHeaders(), body: JSON.stringify(patch) },
    );
    if (!response.ok) await failure(response, 'update the state-encryption setting');
    return (await response.json()) as EncryptionDescription;
  },

  /**
   * Rotate the project's KEK. Backward compatible: transit retains the old
   * versions, so existing state stays readable until the next apply.
   */
  async rotateKey(projectId: string): Promise<EncryptionDescription> {
    const response = await fetch(
      `/api/state/backends/${encodeURIComponent(projectId)}/encryption/rotate`,
      { method: 'POST', headers: jsonHeaders() },
    );
    if (!response.ok) await failure(response, 'rotate the state-encryption key');
    return (await response.json()) as EncryptionDescription;
  },
};

export default stateService;
