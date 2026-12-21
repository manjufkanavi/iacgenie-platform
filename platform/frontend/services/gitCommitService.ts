// SPDX-License-Identifier: MPL-2.0
/**
 * gitCommitService — thin wrapper over POST /api/git/commit (campaign T5).
 *
 * The backend contract lives in platform/backend/routers/git.py:
 *   request  : CommitCodeRequest  { session_id, repo_config_id, branch="main",
 *                                   files: Dict[str,str], commit_message,
 *                                   idempotency_key, metadata? }
 *   response : CommitResponse     { commit_id, commit_sha, branch, repo_url,
 *                                   created_at }
 *
 * Honesty rules (plan #6): there is NO branch/ahead-behind/changed-files/status
 * endpoint on the backend — this service only exposes the single verified
 * /commit seam and surfaces failures via ApiRequestError carrying the server's
 * authored message + code. No invented endpoints, no fabricated success.
 */
import { API_BASE } from '../apiBase';
import { ApiRequestError, getAuthHeaders, readApiError } from './authHeaders';

/** Mirrors the backend CommitResponse model (snake_case, routers/git.py). */
export interface GitCommitResult {
  commit_id: string;
  commit_sha: string;
  branch: string;
  repo_url: string;
  created_at: string;
}

/**
 * Options for {@link commit}. Required fields mirror CommitCodeRequest;
 * `sessionId` defaults to the caller-supplied projectId and `files` defaults
 * to an empty map so a bare "commit box" call still satisfies the pydantic
 * model shape (the server decides whether that is meaningful).
 */
export interface GitCommitOptions {
  /** Commit message (required by the backend `commit_message`). */
  message: string;
  /** Session/config id backing the commit; defaults to the projectId arg. */
  sessionId?: string;
  /** Repository configuration id (git-repositories row id) when known. */
  repoConfigId?: string;
  /** Branch to commit to; the backend default is "main". */
  branch?: string;
  /** Files to commit as path -> content. */
  files?: Record<string, string>;
  /** Idempotency key; generated (UUID) when omitted. */
  idempotencyKey?: string;
  /** Optional metadata passthrough. */
  metadata?: Record<string, unknown>;
}

const generateIdempotencyKey = (): string => {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `commit-${Date.now()}-${Math.random().toString(36).slice(2)}`;
};

/**
 * Commit code via POST /api/git/commit.
 *
 * Throws an {@link ApiRequestError} (status + server-authored message/code)
 * on any non-2xx answer — never resolves to a fake success.
 */
export async function commit(
  projectId: string,
  opts: GitCommitOptions,
): Promise<GitCommitResult> {
  const body = {
    session_id: opts.sessionId ?? projectId,
    repo_config_id: opts.repoConfigId ?? '',
    branch: opts.branch ?? 'main',
    files: opts.files ?? {},
    commit_message: opts.message,
    idempotency_key: opts.idempotencyKey ?? generateIdempotencyKey(),
    ...(opts.metadata !== undefined ? { metadata: opts.metadata } : {}),
  };

  const response = await fetch(`${API_BASE}/api/git/commit`, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify(body),
  });

  if (!response.ok) {
    // POST /commit answers failures as {"detail": {"error": {message, type,
    // code}}} (routers/git.py). readApiError understands the flatter
    // {"detail": {message, code}} shape, so unwrap the extra `error` layer
    // here first — still keeping the server's authored message + code.
    let parsedBody: unknown;
    try {
      // Prefer a clone so callers can still consume the original stream; some
      // runtimes/doubles lack clone(), so fall back to the response itself.
      const readable =
        typeof response.clone === 'function' ? response.clone() : response;
      parsedBody = await readable.json();
    } catch {
      parsedBody = undefined;
    }
    const detail = (parsedBody as { detail?: unknown } | undefined)?.detail;
    const errorNode = (detail as { error?: unknown } | undefined)?.error;
    if (errorNode && typeof errorNode === 'object') {
      const { message, code } = errorNode as { message?: unknown; code?: unknown };
      const fallback = `Failed to commit code (HTTP ${response.status})`;
      throw new ApiRequestError(
        typeof message === 'string' && message.trim() ? message : fallback,
        response.status,
        typeof code === 'string' && code.trim() ? code : undefined,
      );
    }
    throw await readApiError(response, `Failed to commit code (HTTP ${response.status})`);
  }

  const data = (await response.json()) as Partial<GitCommitResult>;
  return {
    commit_id: data.commit_id ?? '',
    commit_sha: data.commit_sha ?? '',
    branch: data.branch ?? body.branch,
    repo_url: data.repo_url ?? '',
    created_at: data.created_at ?? '',
  };
}
