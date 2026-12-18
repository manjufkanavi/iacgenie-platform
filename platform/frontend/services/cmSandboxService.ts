// SPDX-License-Identifier: MPL-2.0
/**
 * CM deployment-sandbox service (kanban t_fbe99a95).
 *
 * Thin wrapper over the four `/api/cm/<project>/sandbox*` endpoints added in
 * routers/cm.py (deploy / status / teardown / logs). Conventions copied from
 * `cmService.ts`: `getAuthHeaders()` on every call, JSON parsing, and a thrown
 * error carrying the backend's authored `message` PLUS its machine code — the
 * sandbox UI needs to react to `SANDBOX_DISABLED` / `SIM_POLICY_REFUSED` /
 * `NO_PLAYBOOK` individually, so the code rides along on `CmSandboxError`.
 *
 * HONESTY RULE CARRIED OVER: every sandbox response carries `sim: true` and a
 * watermark string. Nothing here presents a sandbox verdict as a real deploy.
 */
import { getAuthHeaders } from './authHeaders';

/** Thrown for any non-OK sandbox response; carries HTTP status + error code. */
export class CmSandboxError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(message: string, status: number, code: string) {
    super(message);
    this.name = 'CmSandboxError';
    this.status = status;
    this.code = code;
  }
}

export interface SandboxDeployRequest {
  /** Sandbox node containers to spawn (backend enforces 1-10). */
  node_count?: number;
  /** Override the tool's default sandbox node image. */
  image?: string;
  /** filename -> content mapping written into the sandbox workspace. */
  playbooks?: Record<string, string>;
}

export interface SandboxStageResult {
  exit_code: number | null;
  timed_out: boolean | null;
  output_tail: string | null;
}

export interface SandboxReport {
  profile?: string | null;
  fidelity?: string | null;
  mutates?: boolean;
  node_count?: number;
  image?: string | null;
  cm_tool?: string | null;
  [key: string]: unknown;
}

export interface SandboxDeployResult {
  run_id: string | null;
  session_id: string;
  /** Names of the throwaway node containers spawned for this run. */
  containers: string[];
  converge: SandboxStageResult;
  verify: SandboxStageResult;
  report: SandboxReport;
  sim: boolean;
  watermark: string;
}

export interface SandboxContainerInfo {
  name: string;
  image: string;
  status: string;
}

export interface SandboxLastRun {
  id?: string;
  status?: string;
  exit_code?: number | null;
  created_at?: string | null;
  summary?: Record<string, unknown> | null;
}

export interface SandboxPolicy {
  enabled: boolean;
  profile: string | null;
  cm_tool: string | null;
  node_count: number | null;
  image: string | null;
}

export interface SandboxStatus {
  policy: SandboxPolicy | null;
  containers: SandboxContainerInfo[];
  last_run: SandboxLastRun | null;
  sim: boolean;
  watermark: string;
}

export interface SandboxTeardownResult {
  removed: number;
  sim: boolean;
  watermark: string;
}

export interface SandboxLogs {
  run_id: string;
  status: string;
  exit_code: number | null;
  log_tail: string;
  sim: boolean;
  watermark: string;
}

const jsonHeaders = (): Record<string, string> => ({
  ...getAuthHeaders(),
  'Content-Type': 'application/json',
});

/** Pull the backend's authored message + code out of a FastAPI error envelope. */
const failure = async (response: Response, verb: string): Promise<never> => {
  let message = '';
  let code = '';
  try {
    const body = await response.json();
    const detail = body?.detail;
    message =
      detail?.message || body?.message || (typeof detail === 'string' ? detail : '') || '';
    code = detail?.error || detail?.code || body?.error || body?.code || '';
  } catch {
    // Non-JSON error body: fall back to the status line below.
  }
  throw new CmSandboxError(
    message || `Failed to ${verb}: ${response.statusText}`,
    response.status,
    code,
  );
};

const getJson = async <T>(url: string, verb: string): Promise<T> => {
  const response = await fetch(url, { headers: getAuthHeaders() });
  if (!response.ok) await failure(response, verb);
  return (await response.json()) as T;
};

const base = (projectId: string): string =>
  `/api/cm/${encodeURIComponent(projectId)}/sandbox`;

export const cmSandboxService = {
  /**
   * Converge + verify against throwaway sandbox containers. Returns 202 with
   * the full stage results; throws `CmSandboxError` (409 SANDBOX_DISABLED /
   * SIM_POLICY_REFUSED / NO_PLAYBOOK, 422 invalid body, ...) otherwise.
   */
  async deploy(
    projectId: string,
    body: SandboxDeployRequest = {},
  ): Promise<SandboxDeployResult> {
    const response = await fetch(`${base(projectId)}/deploy`, {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify(body),
    });
    if (!response.ok) await failure(response, 'deploy the sandbox stack');
    return (await response.json()) as SandboxDeployResult;
  },

  /** Policy summary + live sandbox containers + last sandbox run, if any. */
  async status(projectId: string): Promise<SandboxStatus> {
    return getJson<SandboxStatus>(`${base(projectId)}/status`, 'load the sandbox status');
  },

  /**
   * Remove throwaway sandbox containers by label. Omit `sessionId` to sweep
   * ALL sessions of this project. Idempotent: zero removed is a success.
   */
  async teardown(projectId: string, sessionId?: string): Promise<SandboxTeardownResult> {
    const url = sessionId
      ? `${base(projectId)}?session_id=${encodeURIComponent(sessionId)}`
      : base(projectId);
    const response = await fetch(url, {
      method: 'DELETE',
      headers: getAuthHeaders(),
    });
    if (!response.ok) await failure(response, 'tear down the sandbox containers');
    return (await response.json()) as SandboxTeardownResult;
  },

  /** Output tail of one persisted sandbox run (404 RUN_NOT_FOUND otherwise). */
  async logs(projectId: string, runId: string): Promise<SandboxLogs> {
    return getJson<SandboxLogs>(
      `${base(projectId)}/logs/${encodeURIComponent(runId)}`,
      'load the sandbox run logs',
    );
  },
};

export default cmSandboxService;