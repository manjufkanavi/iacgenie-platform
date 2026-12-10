// SPDX-License-Identifier: MPL-2.0
/**
 * Typed readers for the OpenTofu session endpoints added by VFY-1.4 (VFY-1.4).
 *
 * Contract consumed here (implemented server-side in parallel):
 *   GET  /api/tofu/<sid>/status                        -> runs[] + snapshots[] (+ files, last_stage)
 *   GET  /api/tofu/<sid>/file/<path>                   -> text/plain body
 *   GET  /api/tofu/<sid>/snapshots/<name>/files        -> { snapshot, stage, attempt, created_at, files[], truncated }
 *   POST /api/tofu/<sid>/revert  {"snapshot": name}    -> { session_id, snapshot, restored, files[], skipped[] }
 *
 * The auth pattern mirrors `useTofuStages` (bearer token from the local auth
 * service with a `localStorage` fallback). Contents are NEVER logged: file
 * bodies travel straight to the editor and error paths surface only status and
 * server-supplied detail strings.
 */
import { API_BASE } from '../apiBase';
import { localAuthService } from './localAuthService';

export interface TofuRunRow {
  id: string;
  stage: string;
  attempt: number;
  status: string;
  exit_code: number | null;
  duration_ms: number | null;
  created_at: string | null;
  diagnostics_count: number;
}

export interface TofuSnapshotRow {
  name: string;
  stage: string;
  attempt: number;
  created_at: string | null;
  file_count: number;
}

export interface TofuStatusExtras {
  runs: TofuRunRow[];
  snapshots: TofuSnapshotRow[];
  files?: string[];
  last_stage?: unknown;
}

export interface SnapshotFile {
  path: string;
  content: string;
}

export interface SnapshotFilesResponse {
  files: SnapshotFile[];
  truncated: boolean;
  stage?: string;
  attempt?: number;
  created_at?: string | null;
}

export interface RevertResult {
  restored: number;
  files: string[];
  skipped: string[];
}

// ---------------------------------------------------------------------------
// Transport plumbing
// ---------------------------------------------------------------------------

const readAuthToken = (): string | null => {
  try {
    const token = localAuthService.getAuthToken();
    if (token) return token;
  } catch (err) {
    console.debug('[tofu-session] auth service lookup failed:', err);
  }
  try {
    return localStorage.getItem('iacgenie_token');
  } catch (err) {
    console.debug('[tofu-session] localStorage unavailable:', err);
    return null;
  }
};

/** Path segments encoded individually so directory structure survives. */
const encodePath = (path: string): string =>
  path
    .split('/')
    .map((segment) => encodeURIComponent(segment))
    .join('/');

const baseUrl = (sessionId: string): string =>
  `${API_BASE}/api/tofu/${encodeURIComponent(sessionId)}`;

/** Pull a human-readable detail out of a FastAPI-style error body. */
const detailFromBody = async (res: Response): Promise<string> => {
  try {
    const text = await res.text();
    if (!text) return '';
    try {
      const parsed = JSON.parse(text) as { detail?: unknown; message?: unknown; error?: unknown };
      if (parsed && typeof parsed === 'object') {
        if (typeof parsed.detail === 'string') return parsed.detail;
        if (typeof parsed.message === 'string') return parsed.message;
        if (typeof parsed.error === 'string') return parsed.error;
      }
    } catch {
      // Non-JSON body: fall through to the raw text (bounded below).
    }
    return text.slice(0, 300);
  } catch (err) {
    console.debug('[tofu-session] unreadable error body:', err);
    return '';
  }
};

/** Error carrying the HTTP status so callers can phrase failures precisely. */
export class TofuSessionError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = 'TofuSessionError';
    this.status = status;
  }
}

/** Bearer-token fetch. Refuses up front when there is no token to present. */
const authorize = async (url: string, init: RequestInit): Promise<Response> => {
  const token = readAuthToken();
  if (!token) {
    // Honest refusal rather than a guaranteed 401 round trip.
    throw new TofuSessionError('Sign in required to read tofu session data.', 0);
  }
  return fetch(url, {
    ...init,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(init.headers || {}),
    },
  });
};

/** Turn a non-ok response into an honest Error built from server detail/status. */
const ensureOk = async (res: Response, subject: string): Promise<void> => {
  if (res.ok) return;
  const detail = await detailFromBody(res);
  const reason = detail || res.statusText || `HTTP ${res.status}`;
  throw new TofuSessionError(`${subject} request failed (HTTP ${res.status}): ${reason}`, res.status);
};

const asNullableNumber = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

const asNumber = (value: unknown, fallback: number): number => {
  const parsed = asNullableNumber(value);
  return parsed === null ? fallback : parsed;
};

const asStringOrNull = (value: unknown): string | null =>
  typeof value === 'string' ? value : null;

const asStringArray = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];

// ---------------------------------------------------------------------------
// Readers
// ---------------------------------------------------------------------------

/** Status extras: run ledger (newest-first) plus retained snapshots. Missing keys tolerate to []. */
export async function getTofuStatus(sessionId: string): Promise<TofuStatusExtras> {
  const res = await authorize(`${baseUrl(sessionId)}/status`, { method: 'GET' });
  await ensureOk(res, 'tofu status');
  let body: unknown = null;
  try {
    body = await res.json();
  } catch (err) {
    console.debug('[tofu-session] unparsable status body:', err);
  }
  const parsed = body && typeof body === 'object' ? (body as Record<string, unknown>) : {};

  const rawRuns = Array.isArray(parsed.runs) ? parsed.runs : [];
  const runs: TofuRunRow[] = rawRuns
    .filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object')
    .map((row) => ({
      id: typeof row.id === 'string' ? row.id : '',
      stage: typeof row.stage === 'string' ? row.stage : '',
      attempt: asNumber(row.attempt, 0),
      status: typeof row.status === 'string' ? row.status : '',
      exit_code: asNullableNumber(row.exit_code),
      duration_ms: asNullableNumber(row.duration_ms),
      created_at: asStringOrNull(row.created_at),
      diagnostics_count: asNumber(row.diagnostics_count, 0),
    }));

  const rawSnapshots = Array.isArray(parsed.snapshots) ? parsed.snapshots : [];
  const snapshots: TofuSnapshotRow[] = rawSnapshots
    .filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object')
    .map((row) => ({
      name: typeof row.name === 'string' ? row.name : '',
      stage: typeof row.stage === 'string' ? row.stage : '',
      attempt: asNumber(row.attempt, 0),
      created_at: asStringOrNull(row.created_at),
      file_count: asNumber(row.file_count, 0),
    }));

  const extras: TofuStatusExtras = { runs, snapshots };
  if (Array.isArray(parsed.files)) extras.files = asStringArray(parsed.files);
  if (parsed.last_stage !== undefined) extras.last_stage = parsed.last_stage;
  return extras;
}

/** Bodies of one retained snapshot. `truncated` is relayed verbatim from the server. */
export async function getSnapshotFiles(
  sessionId: string,
  snapshotName: string
): Promise<SnapshotFilesResponse> {
  const res = await authorize(
    `${baseUrl(sessionId)}/snapshots/${encodeURIComponent(snapshotName)}/files`,
    { method: 'GET' }
  );
  await ensureOk(res, `tofu snapshot ${snapshotName}`);
  let body: unknown = null;
  try {
    body = await res.json();
  } catch (err) {
    console.debug('[tofu-session] unparsable snapshot body:', err);
  }
  const parsed = body && typeof body === 'object' ? (body as Record<string, unknown>) : {};

  const rawFiles = Array.isArray(parsed.files) ? parsed.files : [];
  const files: SnapshotFile[] = rawFiles
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object')
    .filter((entry) => typeof entry.path === 'string' && (entry.path as string).length > 0)
    .map((entry) => ({
      path: entry.path as string,
      content: typeof entry.content === 'string' ? entry.content : '',
    }));

  const response: SnapshotFilesResponse = {
    files,
    truncated: parsed.truncated === true,
  };
  if (typeof parsed.stage === 'string') response.stage = parsed.stage;
  if (typeof parsed.attempt === 'number') response.attempt = parsed.attempt;
  if (parsed.created_at !== undefined) response.created_at = asStringOrNull(parsed.created_at);
  return response;
}

/** Restore the sandbox to a retained snapshot. Returns the server's own accounting. */
export async function revertSnapshot(sessionId: string, snapshotName: string): Promise<RevertResult> {
  const res = await authorize(`${baseUrl(sessionId)}/revert`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ snapshot: snapshotName }),
  });
  await ensureOk(res, `tofu revert to ${snapshotName}`);
  let body: unknown = null;
  try {
    body = await res.json();
  } catch (err) {
    console.debug('[tofu-session] unparsable revert body:', err);
  }
  const parsed = body && typeof body === 'object' ? (body as Record<string, unknown>) : {};
  return {
    restored: asNumber(parsed.restored, 0),
    files: asStringArray(parsed.files),
    skipped: asStringArray(parsed.skipped),
  };
}

/** Plain-text body of one sandbox file. 404 becomes an explicit "not found" error. */
export async function readTofuFile(sessionId: string, path: string): Promise<string> {
  const res = await authorize(`${baseUrl(sessionId)}/file/${encodePath(path)}`, { method: 'GET' });
  if (!res.ok) {
    if (res.status === 404) {
      throw new TofuSessionError(`File not found: ${path} (HTTP 404)`, res.status);
    }
    await ensureOk(res, `tofu file ${path}`);
  }
  return res.text();
}

const tofuSessionService = {
  getTofuStatus,
  getSnapshotFiles,
  revertSnapshot,
  readTofuFile,
};

export default tofuSessionService;
