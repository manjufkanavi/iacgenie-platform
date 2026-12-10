// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for the simulated-apply lifecycle endpoints (VFY-3.4).
 *
 * Contract consumed here (shipped server-side by VFY-3.2/3.3, extended by VFY-3.4):
 *   GET  /api/tofu/<sid>/sim-report    -> { session_id, sim_target, sim_enabled,
 *                                           sim_profile_id, report }
 *   GET  /api/tofu/<sid>/sim-templates -> { session_id, variants: [...] }
 *   POST /api/tofu/<sid>/sim-template  <- { variant }        (materialise curated stack)
 *   POST /api/tofu/<sid>/sim-verify    -> { items, total, found_count, missing_count,
 *                                           all_found, endpoint, checked_at, ... }
 *   GET  /api/tofu/<sid>/sim-status    -> { session_id, status, state }
 *   POST /api/tofu/<sid>/sim-destroy   -> descriptor { ok, reason, absence, ... }
 *   POST /api/tofu/<sid>/sim-policy    <- { sim_target, sim_profile_id? }
 *
 * Everything here talks to FLOCi — the local AWS emulator (:4566). Nothing in this
 * module ever implies a real cloud account is involved.
 *
 * Transport/auth/error handling deliberately mirrors `tofuPlanService`: bearer token
 * from the local auth service with a `localStorage` fallback, a typed error carrying
 * the HTTP status, and never logging response bodies. Network failures surface as
 * `status === 0` so callers can tell "offline / unrouted" apart from a server verdict.
 */
import { API_BASE } from '../apiBase';
import { localAuthService } from './localAuthService';

// ---------------------------------------------------------------------------
// Types (mirror platform/backend routers/tofu.py sim cluster)
// ---------------------------------------------------------------------------

export interface SimPolicyInfo {
  session_id: string;
  sim_target: 'none' | 'floci' | string;
  sim_enabled: boolean;
  sim_profile_id: string | null;
  report: Record<string, unknown> | null;
}

export interface SimVariant {
  id: string;
  description?: string;
  [k: string]: unknown;
}

export interface SimVerifyItem {
  resource: string;
  expected?: string | null;
  found: boolean | null;
  note?: string | null;
}

export interface SimVerifyResult {
  session_id?: string;
  schema_version?: number;
  checked_at?: string;
  endpoint?: string;
  items: SimVerifyItem[];
  total: number;
  found_count: number;
  missing_count: number;
  all_found: boolean;
}

export interface SimAbsenceItem {
  resource: string;
  expected?: string | null;
  present: boolean;
}

export interface SimAbsence {
  checked_at?: string;
  endpoint?: string;
  items: SimAbsenceItem[];
  total: number;
  remaining_count: number;
  all_gone: boolean;
}

export interface SimRetentionState {
  schema_version?: number;
  session_id?: string;
  status: 'none' | 'retained' | 'destroy_in_progress' | 'destroyed' | 'destroy_failed' | string;
  applied_at?: string | null;
  retention_hours?: number | null;
  destroy_due_at?: string | null;
  verify?: SimVerifyResult | null;
  artifacts?: unknown[];
  destroy?: Record<string, unknown> | null;
}

export interface SimStatusResponse {
  session_id: string;
  status: string;
  state: SimRetentionState | null;
}

export interface SimDestroyDescriptor {
  session_id?: string;
  status?: string;
  ok?: boolean;
  reason?: string;
  resources_destroyed?: number | null;
  already_destroyed?: boolean;
  absence?: SimAbsence | null;
}

export type SimProfileId = 'floci-native' | 'transform' | 'plan-only';

export interface SimPolicyRequest {
  sim_target: 'floci' | 'none';
  sim_profile_id?: SimProfileId | null;
}

export interface SimPolicyUpdateResult {
  session_id: string;
  updated: boolean;
  policy: Record<string, unknown>;
}

// ---------------------------------------------------------------------------
// Errors + transport (mirrors tofuPlanService)
// ---------------------------------------------------------------------------

/** Error carrying the HTTP status (0 == never reached the server). */
export class SimLifecycleError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = 'SimLifecycleError';
    this.status = status;
  }
}

const readAuthToken = (): string | null => {
  try {
    const token = localAuthService.getAuthToken();
    if (token) return token;
  } catch (err) {
    console.debug('[sim-lifecycle] auth service lookup failed:', err);
  }
  try {
    return localStorage.getItem('iacgenie_token');
  } catch (err) {
    console.debug('[sim-lifecycle] localStorage unavailable:', err);
    return null;
  }
};

const baseUrl = (sessionId: string): string =>
  `${API_BASE}/api/tofu/${encodeURIComponent(sessionId)}`;

const authorize = async (url: string, init: RequestInit): Promise<Response> => {
  const token = readAuthToken();
  if (!token) {
    throw new SimLifecycleError('Sign in required to read simulated apply data.', 0);
  }
  return fetch(url, {
    ...init,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(init.headers || {}),
    },
  });
};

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
      // Non-JSON body: fall through to the bounded raw text below.
    }
    return text.slice(0, 300);
  } catch (err) {
    console.debug('[sim-lifecycle] unreadable error body:', err);
    return '';
  }
};

const ensureOk = async (res: Response, subject: string): Promise<void> => {
  if (res.ok) return;
  const detail = await detailFromBody(res);
  const reason = detail || res.statusText || `HTTP ${res.status}`;
  throw new SimLifecycleError(`${subject} failed (HTTP ${res.status}): ${reason}`, res.status);
};

/**
 * One transport funnel: authorise, translate offline/no-auth into status 0,
 * raise a typed error for any non-2xx, and hand back a plain object body.
 */
const sendRequest = async (
  url: string,
  init: RequestInit,
  subject: string
): Promise<Record<string, unknown>> => {
  let res: Response;
  try {
    res = await authorize(url, init);
  } catch (err) {
    if (err instanceof SimLifecycleError) throw err;
    console.debug(`[sim-lifecycle] ${subject} transport failure:`, err);
    throw new SimLifecycleError(`${subject} could not reach the simulator (network error).`, 0);
  }
  await ensureOk(res, subject);
  try {
    const json = (await res.json()) as unknown;
    if (json && typeof json === 'object') return json as Record<string, unknown>;
  } catch (err) {
    console.debug(`[sim-lifecycle] unparsable ${subject} body:`, err);
  }
  return {};
};

// ---------------------------------------------------------------------------
// Defensive normalisers (the backend shapes these; we tolerate drift)
// ---------------------------------------------------------------------------

const asString = (value: unknown, fallback = ''): string =>
  typeof value === 'string' ? value : fallback;

const asStringOrNull = (value: unknown): string | null =>
  typeof value === 'string' ? value : null;

const asNumberOrNull = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

const asRecord = (value: unknown): Record<string, unknown> | null =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;

const asRecordArray = (value: unknown): Record<string, unknown>[] =>
  Array.isArray(value)
    ? value.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    : [];

const asFoundFlag = (value: unknown): boolean | null =>
  value === true ? true : value === false ? false : null;

/** Normalise a `/sim-verify` (or embedded lifecycle) checklist, whatever shape arrives. */
const normaliseVerify = (value: unknown): SimVerifyResult | null => {
  const obj = asRecord(value);
  if (!obj) return null;
  const items: SimVerifyItem[] = asRecordArray(obj.items)
    .map((row): SimVerifyItem | null => {
      const resource = asString(row.resource);
      if (!resource) return null;
      return {
        resource,
        expected: asStringOrNull(row.expected),
        found: asFoundFlag(row.found),
        note: asStringOrNull(row.note),
      };
    })
    .filter((item): item is SimVerifyItem => item !== null);
  const foundCount = items.filter((item) => item.found === true).length;
  const missingCount = items.filter((item) => item.found === false).length;
  const total =
    typeof obj.total === 'number' && Number.isFinite(obj.total) ? obj.total : items.length;
  return {
    session_id: asStringOrNull(obj.session_id) ?? undefined,
    schema_version: asNumberOrNull(obj.schema_version) ?? undefined,
    checked_at: asStringOrNull(obj.checked_at) ?? undefined,
    endpoint: asStringOrNull(obj.endpoint) ?? undefined,
    items,
    total,
    found_count:
      typeof obj.found_count === 'number' && Number.isFinite(obj.found_count)
        ? obj.found_count
        : foundCount,
    missing_count:
      typeof obj.missing_count === 'number' && Number.isFinite(obj.missing_count)
        ? obj.missing_count
        : missingCount,
    all_found:
      typeof obj.all_found === 'boolean' ? obj.all_found : missingCount === 0 && items.length > 0,
  };
};

const normaliseAbsence = (value: unknown): SimAbsence | null => {
  const obj = asRecord(value);
  if (!obj) return null;
  const items: SimAbsenceItem[] = asRecordArray(obj.items)
    .map((row): SimAbsenceItem | null => {
      const resource = asString(row.resource);
      if (!resource) return null;
      return {
        resource,
        expected: asStringOrNull(row.expected),
        present: row.present === true,
      };
    })
    .filter((item): item is SimAbsenceItem => item !== null);
  const remaining = items.filter((item) => item.present).length;
  return {
    checked_at: asStringOrNull(obj.checked_at) ?? undefined,
    endpoint: asStringOrNull(obj.endpoint) ?? undefined,
    items,
    total: typeof obj.total === 'number' && Number.isFinite(obj.total) ? obj.total : items.length,
    remaining_count:
      typeof obj.remaining_count === 'number' && Number.isFinite(obj.remaining_count)
        ? obj.remaining_count
        : remaining,
    all_gone: typeof obj.all_gone === 'boolean' ? obj.all_gone : remaining === 0,
  };
};

const normaliseRetention = (value: unknown): SimRetentionState | null => {
  const obj = asRecord(value);
  if (!obj) return null;
  const verify = normaliseVerify(obj.verify);
  const artifacts = Array.isArray(obj.artifacts) ? obj.artifacts : [];
  return {
    schema_version: asNumberOrNull(obj.schema_version) ?? undefined,
    session_id: asStringOrNull(obj.session_id) ?? undefined,
    status: asString(obj.status, 'none'),
    applied_at: asStringOrNull(obj.applied_at),
    retention_hours: asNumberOrNull(obj.retention_hours),
    destroy_due_at: asStringOrNull(obj.destroy_due_at),
    verify,
    artifacts,
    destroy: asRecord(obj.destroy),
  };
};

// ---------------------------------------------------------------------------
// Readers + mutators
// ---------------------------------------------------------------------------

/** Current server-resolved simulation policy for the session (never throws offline-safe). */
export async function getSimPolicy(sessionId: string): Promise<SimPolicyInfo> {
  const body = await sendRequest(`${baseUrl(sessionId)}/sim-report`, { method: 'GET' }, 'sim policy read');
  return {
    session_id: asString(body.session_id, sessionId),
    sim_target: asString(body.sim_target, 'none'),
    sim_enabled: body.sim_enabled === true,
    sim_profile_id: asStringOrNull(body.sim_profile_id),
    report: asRecord(body.report),
  };
}

/** Curated Floci-ready template catalogue (ids: simple / moderate / workshop). */
export async function listSimVariants(sessionId: string): Promise<SimVariant[]> {
  const body = await sendRequest(
    `${baseUrl(sessionId)}/sim-templates`,
    { method: 'GET' },
    'template catalogue read'
  );
  return asRecordArray(body.variants)
    .map((row): SimVariant | null => {
      const id = asString(row.id);
      if (!id) return null;
      const description = asStringOrNull(row.description);
      return { ...row, id, ...(description === null ? {} : { description }) };
    })
    .filter((variant): variant is SimVariant => variant !== null);
}

/** Materialise a curated Floci stack into the sandbox (overwrites main.tf/tfvars). */
export async function materializeSimTemplate(
  sessionId: string,
  variant: string
): Promise<unknown> {
  return sendRequest(
    `${baseUrl(sessionId)}/sim-template`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ variant }),
    },
    'template materialization'
  );
}

/** Ask Floci whether every planned resource really exists there. */
export async function verifySimResources(sessionId: string): Promise<SimVerifyResult> {
  const body = await sendRequest(
    `${baseUrl(sessionId)}/sim-verify`,
    { method: 'POST' },
    'resource verification'
  );
  return (
    normaliseVerify(body) ?? {
      session_id: asStringOrNull(body.session_id) ?? undefined,
      items: [],
      total: 0,
      found_count: 0,
      missing_count: 0,
      all_found: false,
    }
  );
}

/** Retention/teardown lifecycle state for the session (null state == never applied). */
export async function getSimStatus(sessionId: string): Promise<SimStatusResponse> {
  const body = await sendRequest(`${baseUrl(sessionId)}/sim-status`, { method: 'GET' }, 'sim status read');
  return {
    session_id: asString(body.session_id, sessionId),
    status: asString(body.status, 'none'),
    state: normaliseRetention(body.state),
  };
}

/** Tear the Floci stack down now and prove the namespace empty. */
export async function destroySimResources(sessionId: string): Promise<SimDestroyDescriptor> {
  const body = await sendRequest(
    `${baseUrl(sessionId)}/sim-destroy`,
    { method: 'POST' },
    'stack teardown'
  );
  return {
    session_id: asStringOrNull(body.session_id) ?? undefined,
    status: asStringOrNull(body.status) ?? undefined,
    ok: typeof body.ok === 'boolean' ? body.ok : undefined,
    reason: asStringOrNull(body.reason) ?? undefined,
    resources_destroyed: asNumberOrNull(body.resources_destroyed),
    already_destroyed: typeof body.already_destroyed === 'boolean' ? body.already_destroyed : undefined,
    absence: normaliseAbsence(body.absence),
  };
}

/** Persist the operator's simulation intent (server still decides at apply time). */
export async function setSimPolicy(
  sessionId: string,
  req: SimPolicyRequest
): Promise<SimPolicyUpdateResult> {
  const payload: Record<string, unknown> = { sim_target: req.sim_target };
  if (req.sim_profile_id !== undefined) payload.sim_profile_id = req.sim_profile_id;
  const body = await sendRequest(
    `${baseUrl(sessionId)}/sim-policy`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
    'simulation policy update'
  );
  return {
    session_id: asString(body.session_id, sessionId),
    updated: body.updated === true,
    policy: asRecord(body.policy) ?? {},
  };
}

const simLifecycleService = {
  getSimPolicy,
  listSimVariants,
  materializeSimTemplate,
  verifySimResources,
  getSimStatus,
  destroySimResources,
  setSimPolicy,
};

export default simLifecycleService;
