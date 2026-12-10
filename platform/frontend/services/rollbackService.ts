// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for the F7.9 rollback endpoints (one-click "go back" for a tofu session).
 *
 * Contract consumed here (implemented server-side by F7.9 in `routers/tofu.py`):
 *   GET  /api/tofu/<sid>/rollback-artifacts -> { session_id, artifacts: [...], count }
 *   POST /api/tofu/<sid>/rollback           -> { session_id, rolled_back: true, artifact,
 *                                                 safety_backup, state, code,
 *                                                 approval_revoked, notice }
 *                                              (404 unknown session/artifact,
 *                                               409 e.g. "artifact carries no state bytes",
 *                                               503 { detail: { gate, reason } } safety net down)
 *
 * An ARTIFACT is one immutable pre-apply (or pre-restore) triad: state bytes + code
 * tree + plan digest, addressed by `locator` in MinIO or on the sandbox filesystem.
 * Restoring one captures a `pre_restore` SAFETY BACKUP of whatever is live RIGHT NOW,
 * verifies the read-back state sha256, wipes-and-restores the code tree and REVOKES the
 * plan approval - so the next apply demands a fresh plan + approve. Nothing here claims
 * infrastructure that already changed gets reverted; the server says that plainly and we
 * relay it verbatim.
 *
 * Auth mirrors `tofuPlanService` / `tofuSessionService`: bearer token from the local auth
 * service with a `localStorage` fallback. Response bodies are never logged.
 */
import { API_BASE } from '../apiBase';
import { localAuthService } from './localAuthService';

// ---------------------------------------------------------------------------
// Types (mirror backend services/rollback_artifacts.py)
// ---------------------------------------------------------------------------

export interface RollbackArtifact {
  id: string;
  project_id: string;
  session_id: string | null;
  artifact_seq: number;
  purpose: 'pre_apply' | 'pre_restore';
  storage: 'minio' | 'fs';
  /** Object-key prefix (MinIO) or sandbox-relative path (filesystem). */
  locator: string;
  state_present: boolean;
  state_sha256: string | null;
  state_size_bytes: number | null;
  code_sha256: string;
  code_size_bytes: number;
  code_file_count: number;
  plan_present: boolean;
  plan_sha256: string | null;
  approved_plan_sha256: string | null;
  apply_run_id: string | null;
  actor_uid: string | null;
  /** Non-null once this artifact has been CONSUMED by a rollback. */
  rolled_back_at: string | null;
  created_at: string;
}

/** Descriptor of the `pre_restore` backup taken BEFORE the restore happened. */
export interface RollbackSafetyBackup {
  artifact_id?: string;
  [k: string]: unknown;
}

export interface RollbackResult {
  session_id: string;
  rolled_back: boolean;
  /** The artifact row that was consumed (marked `rolled_back_at`). */
  artifact: RollbackArtifact;
  safety_backup: RollbackSafetyBackup | null;
  state: {
    target: string;
    sha256_verified: boolean;
    size_bytes: number;
  };
  code: {
    restored: string[];
    skipped: string[];
    wiped: number;
  };
  approval_revoked: boolean;
  notice: string;
  /** True when the STATE landed but the code restore was only partly applied. */
  partial?: boolean;
}

// ---------------------------------------------------------------------------
// Errors + transport (mirrors tofuPlanService)
// ---------------------------------------------------------------------------

/**
 * Error carrying the HTTP status AND the server's own `detail` so callers can
 * phrase a refusal precisely. For the F7.9 safety net that detail is the object
 * `{ gate: 'rollback_artifact', reason: '...' }` - `reason` is the sentence an
 * operator must actually read, and it reaches `message` verbatim. When the body
 * carries no `detail` the whole parsed payload (or the bounded raw text) is kept.
 */
export class RollbackError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(message: string, status: number, detail: unknown = null) {
    super(message);
    this.name = 'RollbackError';
    this.status = status;
    this.detail = detail;
  }
}

const readAuthToken = (): string | null => {
  try {
    const token = localAuthService.getAuthToken();
    if (token) return token;
  } catch (err) {
    console.debug('[rollback] auth service lookup failed:', err);
  }
  try {
    return localStorage.getItem('iacgenie_token');
  } catch (err) {
    console.debug('[rollback] localStorage unavailable:', err);
    return null;
  }
};

const baseUrl = (sessionId: string): string =>
  `${API_BASE}/api/tofu/${encodeURIComponent(sessionId)}`;

const authorize = async (url: string, init: RequestInit): Promise<Response> => {
  const token = readAuthToken();
  if (!token) {
    throw new RollbackError('Sign in required to roll back a tofu session.', 0);
  }
  return fetch(url, {
    ...init,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(init.headers || {}),
    },
  });
};

const readBody = async (res: Response): Promise<{ text: string; json: unknown }> => {
  let text = '';
  try {
    text = await res.text();
  } catch (err) {
    console.debug('[rollback] unreadable response body:', err);
    return { text: '', json: null };
  }
  if (!text) return { text: '', json: null };
  try {
    return { text, json: JSON.parse(text) };
  } catch {
    // Plain-text error page/proxy blurb: the raw (bounded) text travels onward.
    return { text, json: null };
  }
};

const firstFilledString = (obj: Record<string, unknown>, keys: string[]): string => {
  for (const key of keys) {
    const value = obj[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  return '';
};

/**
 * The server's OWN words out of a FastAPI-shaped body.
 *
 * Ordered deliberately: `detail.reason` first (the F7.9 structured gate
 * descriptor), then `detail.error` / `detail.message`, then a bare string
 * `detail`, then top-level equivalents. Whatever wins reaches the screen
 * VERBATIM - we never paraphrase a refusal away.
 */
const messageFromJson = (json: unknown): string => {
  if (!json || typeof json !== 'object') return '';
  const body = json as Record<string, unknown>;
  const detail = body.detail;
  if (typeof detail === 'string') return detail.trim();
  if (detail && typeof detail === 'object') {
    const nested = detail as Record<string, unknown>;
    const reason = firstFilledString(nested, ['reason', 'error', 'message']);
    if (reason) return reason;
    // Degenerate descriptor: at least NAME the refusing gate.
    if (typeof nested.gate === 'string' && nested.gate.trim()) return nested.gate.trim();
  }
  return firstFilledString(body, ['message', 'error', 'reason']);
};

/** FastAPI wraps refusals in `detail`; unwrap it, else keep whatever arrived. */
const detailOf = (json: unknown, text: string): unknown => {
  if (json && typeof json === 'object') {
    const body = json as Record<string, unknown>;
    if ('detail' in body) return body.detail ?? null;
    return body;
  }
  return text ? text.slice(0, 300) : null;
};

const failure = async (res: Response, subject: string): Promise<RollbackError> => {
  const { text, json } = await readBody(res);
  const serverWords = messageFromJson(json) || text.trim().slice(0, 300);
  const reason = serverWords || res.statusText || `HTTP ${res.status}`;
  return new RollbackError(
    `${subject} failed (HTTP ${res.status}): ${reason}`,
    res.status,
    detailOf(json, text)
  );
};

// ---------------------------------------------------------------------------
// Defensive normalisers (the backend already shapes these; we tolerate drift)
// ---------------------------------------------------------------------------

const asNumber = (value: unknown, fallback = 0): number =>
  typeof value === 'number' && Number.isFinite(value) ? value : fallback;

const asNullableNumber = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

const asStringOrNull = (value: unknown): string | null =>
  typeof value === 'string' ? value : null;

const asStringArray = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];

/**
 * Wire enum passthrough: a value we do not recognise is passed THROUGH, never
 * rewritten into a plausible-looking guess (an operator debugging a drifted
 * backend deserves the raw string, and the UI simply offers less).
 */
const asWireValue = (value: unknown): string => (typeof value === 'string' ? value : '');

const normaliseArtifact = (value: unknown): RollbackArtifact | null => {
  if (!value || typeof value !== 'object') return null;
  const row = value as Record<string, unknown>;
  const id = typeof row.id === 'string' ? row.id : '';
  if (!id) return null;
  return {
    // Unknown/future columns ride along untouched - the list is read-mostly.
    ...row,
    id,
    project_id: typeof row.project_id === 'string' ? row.project_id : '',
    session_id: asStringOrNull(row.session_id),
    artifact_seq: asNumber(row.artifact_seq),
    purpose: asWireValue(row.purpose) as RollbackArtifact['purpose'],
    storage: asWireValue(row.storage) as RollbackArtifact['storage'],
    locator: typeof row.locator === 'string' ? row.locator : '',
    state_present: row.state_present === true,
    state_sha256: asStringOrNull(row.state_sha256),
    state_size_bytes: asNullableNumber(row.state_size_bytes),
    code_sha256: typeof row.code_sha256 === 'string' ? row.code_sha256 : '',
    code_size_bytes: asNumber(row.code_size_bytes),
    code_file_count: asNumber(row.code_file_count),
    plan_present: row.plan_present === true,
    plan_sha256: asStringOrNull(row.plan_sha256),
    approved_plan_sha256: asStringOrNull(row.approved_plan_sha256),
    apply_run_id: asStringOrNull(row.apply_run_id),
    actor_uid: asStringOrNull(row.actor_uid),
    rolled_back_at: asStringOrNull(row.rolled_back_at),
    created_at: typeof row.created_at === 'string' ? row.created_at : '',
  };
};

// ---------------------------------------------------------------------------
// Readers + mutator
// ---------------------------------------------------------------------------

/**
 * Rollback points captured for a session, NEWEST FIRST (server order preserved).
 *
 * Anything that cannot be rolled back to is still LISTED (an operator auditing
 * why a session has no usable point deserves the truth) - selecting it is the
 * caller's business.
 */
export async function listRollbackArtifacts(sessionId: string): Promise<RollbackArtifact[]> {
  const res = await authorize(`${baseUrl(sessionId)}/rollback-artifacts`, { method: 'GET' });
  if (!res.ok) throw await failure(res, 'Rollback point listing');
  const { json } = await readBody(res);
  const body = json && typeof json === 'object' ? (json as Record<string, unknown>) : {};
  const rows = Array.isArray(body.artifacts) ? body.artifacts : [];
  return rows
    .map(normaliseArtifact)
    .filter((row): row is RollbackArtifact => row !== null);
}

/**
 * Consume a rollback point: restore its state + code over the LIVE session.
 *
 * With `opts.artifactId` omitted the server picks the newest usable `pre_apply`
 * artifact itself. Refusals propagate as {@link RollbackError} keeping the HTTP
 * status and the server's own sentence (`detail.reason` for the 503 safety-net
 * gate) so the UI can repeat them word for word.
 */
export async function rollbackTofuSession(
  sessionId: string,
  opts: { artifactId?: string } = {}
): Promise<RollbackResult> {
  const body = opts.artifactId ? { artifact_id: opts.artifactId } : {};
  const res = await authorize(`${baseUrl(sessionId)}/rollback`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw await failure(res, 'Rollback');
  const { json } = await readBody(res);
  const parsed = json && typeof json === 'object' ? (json as Record<string, unknown>) : {};
  const state =
    parsed.state && typeof parsed.state === 'object'
      ? (parsed.state as Record<string, unknown>)
      : {};
  const code =
    parsed.code && typeof parsed.code === 'object' ? (parsed.code as Record<string, unknown>) : {};
  return {
    session_id: typeof parsed.session_id === 'string' ? parsed.session_id : sessionId,
    rolled_back: parsed.rolled_back === true,
    // The consumed row is echoed by the server; a malformed echo must not throw
    // inside a caller that has ALREADY had its state replaced.
    artifact: (normaliseArtifact(parsed.artifact) ?? {}) as RollbackArtifact,
    safety_backup:
      parsed.safety_backup && typeof parsed.safety_backup === 'object'
        ? (parsed.safety_backup as RollbackSafetyBackup)
        : null,
    state: {
      target: typeof state.target === 'string' ? state.target : '',
      sha256_verified: state.sha256_verified === true,
      size_bytes: asNumber(state.size_bytes),
    },
    code: {
      restored: asStringArray(code.restored),
      skipped: asStringArray(code.skipped),
      wiped: asNumber(code.wiped),
    },
    approval_revoked: parsed.approval_revoked === true,
    notice: typeof parsed.notice === 'string' ? parsed.notice : '',
    partial: parsed.partial === true,
  };
}

const rollbackService = {
  listRollbackArtifacts,
  rollbackTofuSession,
  RollbackError,
};

export default rollbackService;
