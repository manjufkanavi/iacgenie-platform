// SPDX-License-Identifier: MPL-2.0
/**
 * Configuration-management service (EVOLUTION-PLAN F1.5).
 *
 * Thin, honest wrapper over `/api/cm/*` (see `platform/backend/routers/cm.py`).
 * Conventions copied from `gitRepositoryService.ts`: `getAuthHeaders()` on every
 * call, JSON parsing, and a thrown `Error(detail.message)` when the backend
 * refuses - the backend answers structured `{error,message,code}` envelopes, so
 * surfacing `message` keeps the user-facing sentence the one a human wrote.
 *
 * HOUSE RULE CARRIED OVER: `secret_ref` is a Vault/OpenBao KEY *PATH*. Nothing
 * here reads, caches or displays a secret VALUE, and no request ever carries one.
 */
import { getAuthHeaders } from './authHeaders';

export type CmTool = 'none' | 'ansible' | 'chef' | 'puppet';

/** Where a binding's host list came from (migration 024). */
export type InventoryMode = 'tofu_outputs' | 'manual';

export interface CmBinding {
  id: string;
  project_id: string;
  name: string;
  cm_type: Exclude<CmTool, 'none'>;
  inventory: Record<string, unknown>;
  config: Record<string, unknown>;
  /** KV PATH only - never a value. */
  secret_ref: string | null;
  enabled: boolean;
  repo_url: string | null;
  repo_branch: string | null;
  repo_subdir: string | null;
  inventory_mode: InventoryMode;
  created_at?: string;
  updated_at?: string;
}

export type CmRunKind = 'converge' | 'verify' | 'dry-run' | 'preview';
export type CmRunStatus = 'queued' | 'running' | 'succeeded' | 'failed';

export interface CmRun {
  id: string;
  binding_id: string;
  kind: CmRunKind;
  status: CmRunStatus;
  exit_code: number | null;
  summary: Record<string, unknown>;
  error: string | null;
  created_at?: string;
}

export interface CmRepoProbe {
  path: string;
  found: boolean;
}

export interface CmRepoCheckResult {
  ok: boolean;
  probed: CmRepoProbe[];
  checked_at?: string;
}

export interface CmGiteaStatus {
  configured: boolean;
  url: string | null;
}

/** Payload accepted by POST/PUT on a binding (everything optional on PUT). */
export type CmBindingPatch = Partial<Omit<CmBinding, 'id' | 'project_id'>>;

const jsonHeaders = (): Record<string, string> => ({
  ...getAuthHeaders(),
  'Content-Type': 'application/json',
});

/** Pull the backend's authored message out of a FastAPI error envelope. */
const failure = async (response: Response, verb: string): Promise<never> => {
  let detail = '';
  try {
    const body = await response.json();
    detail = body?.detail?.message || body?.message || (typeof body?.detail === 'string' ? body.detail : '');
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

export const cmService = {
  /** Declared bindings for a project (newest first). */
  async listBindings(projectId: string): Promise<CmBinding[]> {
    const data = await getJson<{ bindings?: CmBinding[] }>(
      `/api/cm/${encodeURIComponent(projectId)}/bindings`,
      'load configuration-management bindings',
    );
    return data.bindings || [];
  },

  /** Declare a binding - tool, inventory and (optionally) its repository. */
  async createBinding(projectId: string, body: Record<string, unknown>): Promise<CmBinding> {
    const response = await fetch(`/api/cm/${encodeURIComponent(projectId)}/bindings`, {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify(body),
    });
    if (!response.ok) await failure(response, 'create the configuration-management binding');
    const data = await response.json();
    return data.binding as CmBinding;
  },

  /** Partial update; omitted keys are left untouched by the backend. */
  async updateBinding(projectId: string, bindingId: string, patch: CmBindingPatch): Promise<CmBinding> {
    const response = await fetch(
      `/api/cm/${encodeURIComponent(projectId)}/bindings/${encodeURIComponent(bindingId)}`,
      {
        method: 'PUT',
        headers: jsonHeaders(),
        body: JSON.stringify(patch),
      },
    );
    if (!response.ok) await failure(response, 'update the configuration-management binding');
    const data = await response.json();
    return data.binding as CmBinding;
  },

  /** Run history, newest first. Powers the "Recent runs" table. */
  async listRuns(projectId: string, limit = 5): Promise<CmRun[]> {
    const data = await getJson<{ runs?: CmRun[] }>(
      `/api/cm/${encodeURIComponent(projectId)}/runs?limit=${encodeURIComponent(String(limit))}`,
      'load configuration-management runs',
    );
    return data.runs || [];
  },

  /** Can this deployment talk to a forge at all? (Never carries a token.) */
  async giteaStatus(): Promise<CmGiteaStatus> {
    return getJson<CmGiteaStatus>('/api/cm/gitea/status', 'load the Gitea status');
  },

  /** Probe a repository for a playbook WITHOUT saving anything. */
  async repoCheck(
    projectId: string,
    request: { repo_url: string; repo_branch?: string | null; repo_subdir?: string | null },
  ): Promise<CmRepoCheckResult> {
    const response = await fetch(`/api/cm/${encodeURIComponent(projectId)}/repo-check`, {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify(request),
    });
    if (!response.ok) await failure(response, 'check the repository');
    return (await response.json()) as CmRepoCheckResult;
  },

  /** Available preview mechanisms + fidelity badges (badge tiers). */
  async previewSpecs(projectId: string): Promise<unknown> {
    return getJson(
      `/api/cm/${encodeURIComponent(projectId)}/preview-specs`,
      'load the preview matrix',
    );
  },
};

export default cmService;
