// SPDX-License-Identifier: MPL-2.0
/**
 * Remote-state + encryption + version-ledger service (EVOLUTION-PLAN F2.1/F2.2/F2.3).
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

/** One row of `state_versions` (migration 028) - a captured state snapshot. */
export interface StateVersion {
  id: string;
  version_seq: number;
  created_at?: string | null;
  triggered_by: 'apply' | 'manual' | 'pre_restore' | string;
  actor_uid?: string | null;
  /** Promoted monthly anchor: kept for the archival horizon, never expires. */
  is_archive: boolean;
  retained_until?: string | null;
  size_bytes: number;
  sha256: string;
  object_key: string;
  /**
   * Whether the bytes are STILL in the bucket. `false` after a retention run:
   * the row survives as history, the rollback behind it does not.
   */
  present_in_storage: boolean;
}

/** `GET /api/state/{id}/locks` - OpenTofu's native lock IS an S3 object. */
export interface StateLockStatus {
  project_id: string;
  locked: boolean;
  lock_key?: string | null;
  holder?: { who?: string; version?: string; operation?: string; created?: string } | null;
  last_modified?: string | null;
  /** Server-decided: only an admin may break a lock, and the UI obeys. */
  force_unlock_available: boolean;
}

/** Outcome of a rollback (the pre-restore backup travels with it). */
export interface RestoreResult {
  success: boolean;
  restored: boolean;
  restored_version: StateVersion | null;
  backup_version: StateVersion | null;
  sha256: string;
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

  // -- F2.3: versions, retention, restore, locks, DR export -----------------

  /**
   * The project's state ledger, newest first. `includeExpired` widens the read
   * to snapshots past their retention horizon (history, not necessarily
   * restorable - check `present_in_storage`).
   */
  async listVersions(projectId: string, includeExpired = false): Promise<StateVersion[]> {
    const query = includeExpired ? '?include_expired=true' : '';
    const data = await getJson<{ versions?: StateVersion[] }>(
      `/api/state/${encodeURIComponent(projectId)}/versions${query}`,
      'load the state versions',
    );
    return data.versions || [];
  },

  /** Take an on-demand snapshot of the project's current remote state. */
  async snapshotVersion(projectId: string): Promise<StateVersion> {
    const response = await fetch(
      `/api/state/${encodeURIComponent(projectId)}/versions/snapshot`,
      { method: 'POST', headers: jsonHeaders(), body: JSON.stringify({}) },
    );
    if (!response.ok) await failure(response, 'snapshot the state');
    const data = (await response.json()) as { version?: StateVersion };
    return data.version as StateVersion;
  },

  /**
   * Roll the live state back to one version.
   *
   * `confirmProjectName` must be the project's EXACT name: the BACKEND compares
   * it byte for byte and answers 400 `state_restore_confirmation_mismatch`
   * otherwise. This dialog collects it; it never substitutes for the check.
   */
  async restoreVersion(
    projectId: string,
    versionId: string,
    confirmProjectName: string,
  ): Promise<RestoreResult> {
    const response = await fetch(
      `/api/state/${encodeURIComponent(projectId)}/versions/${encodeURIComponent(versionId)}/restore`,
      {
        method: 'POST',
        headers: jsonHeaders(),
        body: JSON.stringify({ confirm_project_name: confirmProjectName }),
      },
    );
    if (!response.ok) await failure(response, 'restore the state version');
    return (await response.json()) as RestoreResult;
  },

  /** Is anybody holding the state right now, and may WE break it? */
  async getLocks(projectId: string): Promise<StateLockStatus> {
    return getJson<StateLockStatus>(
      `/api/state/${encodeURIComponent(projectId)}/locks`,
      'inspect the state locks',
    );
  },

  /**
   * Break a wedged lock (ADMIN ONLY, reason mandatory). Idempotent: the backend
   * answers `unlocked:false` when nothing was locked, which the UI reports
   * verbatim instead of inventing a victory.
   */
  async forceUnlock(projectId: string, reason: string): Promise<{ unlocked: boolean }> {
    const response = await fetch(
      `/api/state/${encodeURIComponent(projectId)}/locks/force-unlock`,
      { method: 'POST', headers: jsonHeaders(), body: JSON.stringify({ reason }) },
    );
    if (!response.ok) await failure(response, 'force-unlock the state');
    return (await response.json()) as { unlocked: boolean };
  },

  /**
   * Download one version as a DR tar.gz. Fetched WITH the auth headers (a plain
   * `<a href>` would arrive unauthenticated) and handed to the browser as a
   * blob, so the disposition filename the backend chose survives.
   */
  async downloadBundle(projectId: string, versionId: string): Promise<void> {
    const response = await fetch(
      `/api/state/${encodeURIComponent(projectId)}/versions/${encodeURIComponent(versionId)}/bundle`,
      { headers: getAuthHeaders() },
    );
    if (!response.ok) await failure(response, 'download the state bundle');
    const disposition = response.headers.get('content-disposition') || '';
    const match = /filename="?([^";]+)"?/.exec(disposition);
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = match ? match[1] : `${projectId}-${versionId}.tfstate.tar.gz`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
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
