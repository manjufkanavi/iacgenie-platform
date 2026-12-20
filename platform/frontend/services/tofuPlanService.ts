// SPDX-License-Identifier: MPL-2.0
/**
 * Typed readers for the OpenTofu plan-preview + human-gate endpoints (VFY-2.3).
 *
 * Contract consumed here (implemented server-side by VFY-2.2):
 *   GET  /api/tofu/<sid>/plan          -> { session_id, plan, resource_summary,
 *                                          plan_sha256, approved, approval, artifacts }
 *   POST /api/tofu/<sid>/plan/approve  -> { session_id, approved:true, plan_sha256, approval }
 *                                        (409 when there is no plan to approve)
 *   POST /api/tofu/<sid>/plan/revoke   -> { session_id, approved:false, revoked }
 *
 * The `plan` object is the reviewable projection of `tofu show -json` produced by
 * `services/plan_pipeline.parse_show_json`: a resource summary, a (capped) list of
 * per-resource changes with flattened attribute diffs, and the semantic sha256 the
 * approval binds to. Shapes below mirror that parser field-for-field.
 *
 * Auth mirrors `useTofuStages` / `tofuSessionService`: bearer token from the local
 * auth service with a `localStorage` fallback. Response bodies are never logged.
 */
import { API_BASE } from '../apiBase';
import { localAuthService } from './localAuthService';

// ---------------------------------------------------------------------------
// Types (mirror backend services/plan_pipeline.py)
// ---------------------------------------------------------------------------

export type PlanCategory = 'add' | 'change' | 'destroy' | 'noop' | 'read' | 'other';

export interface PlanAttributeUpdate {
  attribute: string;
  before: string | null;
  after: string | null;
}

export interface PlanAttributeDiff {
  added: string[];
  removed: string[];
  updated: PlanAttributeUpdate[];
  unchanged: number;
}

export interface PlanResource {
  address: string;
  type: string | null;
  name: string | null;
  provider_name: string | null;
  mode: string;
  actions: string[];
  category: PlanCategory;
  attributes: PlanAttributeDiff;
}

export interface PlanResourceSummary {
  add: number;
  change: number;
  destroy: number;
  no_op: number;
  read: number;
  total: number;
}

export interface PlanDocument {
  format_version: string | null;
  terraform_version: string | null;
  timestamp: string | null;
  planned_add: number;
  planned_change: number;
  planned_destroy: number;
  resource_summary: PlanResourceSummary;
  resources: PlanResource[];
  resources_truncated: boolean;
  output_changes: number;
}

export interface PlanApproval {
  id?: string;
  session_id?: string;
  plan_sha256?: string;
  plan_run_id?: string | null;
  approved_by?: string;
  comment?: string | null;
  approved_at?: string | null;
}

/** Honest non-preview statuses (services/config_preview.py `_honest_status`). */
export type ConfigPreviewStatus = 'no_playbook' | 'sim_disabled' | 'error';

/**
 * Honest status document — NO `ok`/`output_tail`/`fidelity` keys. The panel must
 * render it as informational, never dress it up as a dry-run result.
 */
export interface ConfigPreviewHonest {
  status: ConfigPreviewStatus | string;
  detail: string;
  tool?: string | null;
  namespace?: string | null;
  sha256?: string | null;
  [extra: string]: unknown;
}

/** Successful CM dry-run preview document (services/config_preview.py doc shape). */
export interface ConfigPreviewDoc {
  session_id: string;
  tool: string;
  mode: 'verify';
  argv: string[];
  exit_code: number | null;
  timed_out: boolean;
  ok: boolean;
  output_tail: string;
  targets: string[];
  profile: string;
  node_topology: string;
  fidelity: 'SIMULATED';
  inputs_digest: string;
  generated_at: string;
  sha256: string;
  /** Honesty note (F4): chef-only today; legacy/cached docs lack the key. */
  note?: string;
}

export type ConfigPreview = ConfigPreviewDoc | ConfigPreviewHonest | null;

export interface TofuPlanResponse {
  session_id: string;
  plan: PlanDocument | null;
  resource_summary: PlanResourceSummary | null;
  plan_sha256: string | null;
  approved: boolean;
  approval: PlanApproval | null;
  artifacts: {
    plan_minio_key?: string | null;
    tfplan_minio_key?: string | null;
  };
  /**
   * P2.2: present ONLY on composite envelopes (`review_mode === 'composite'`).
   * Legacy bodies never carry these keys — the normaliser below conditionally
   * spreads them so legacy consumers see today's shape exactly.
   */
  review_mode?: 'composite';
  config_preview?: ConfigPreview;
}

export interface ApprovePlanResult {
  session_id: string;
  approved: boolean;
  plan_sha256: string | null;
  approval: PlanApproval | null;
  /** P2.2: true when one POST stamped BOTH halves of a composite session. */
  composite?: boolean;
  config_preview_sha256?: string | null;
}

export interface RevokePlanResult {
  session_id: string;
  approved: boolean;
  revoked: boolean;
}

// ---------------------------------------------------------------------------
// Errors + transport (mirrors tofuSessionService)
// ---------------------------------------------------------------------------

/** Error carrying the HTTP status so callers can phrase 404/409 precisely. */
export class TofuPlanError extends Error {
  readonly status: number;
  /** Structured server error code (e.g. 'CONFIG_PREVIEW_REQUIRED'), when given. */
  readonly errorCode?: string;
  /** Server-authored reason line (composite 409s quote the preview state here). */
  readonly reason?: string;

  constructor(
    message: string,
    status: number,
    extra?: { errorCode?: string; reason?: string }
  ) {
    super(message);
    this.name = 'TofuPlanError';
    this.status = status;
    if (extra?.errorCode) this.errorCode = extra.errorCode;
    if (extra?.reason) this.reason = extra.reason;
  }
}

const readAuthToken = (): string | null => {
  try {
    const token = localAuthService.getAuthToken();
    if (token) return token;
  } catch (err) {
    console.debug('[tofu-plan] auth service lookup failed:', err);
  }
  try {
    return localStorage.getItem('iacgenie_token');
  } catch (err) {
    console.debug('[tofu-plan] localStorage unavailable:', err);
    return null;
  }
};

const baseUrl = (sessionId: string): string =>
  `${API_BASE}/api/tofu/${encodeURIComponent(sessionId)}`;

const authorize = async (url: string, init: RequestInit): Promise<Response> => {
  const token = readAuthToken();
  if (!token) {
    throw new TofuPlanError('Sign in required to read tofu plan data.', 0);
  }
  return fetch(url, {
    ...init,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(init.headers || {}),
    },
  });
};

interface ErrorBody {
  message: string;
  errorCode?: string;
  reason?: string;
}

/**
 * Read an error body into a structured shape. String details behave exactly as
 * before; OBJECT details (composite 409 `{error_code, message, reason, ...}`,
 * routers/tofu.py) are unwrapped instead of degrading to raw JSON text.
 */
const readErrorBody = async (res: Response): Promise<ErrorBody> => {
  try {
    const text = await res.text();
    if (!text) return { message: '' };
    try {
      const parsed = JSON.parse(text) as { detail?: unknown; message?: unknown; error?: unknown };
      if (parsed && typeof parsed === 'object') {
        if (typeof parsed.detail === 'string') return { message: parsed.detail };
        if (parsed.detail && typeof parsed.detail === 'object') {
          const detail = parsed.detail as Record<string, unknown>;
          const message =
            typeof detail.message === 'string'
              ? detail.message
              : typeof detail.error === 'string'
              ? detail.error
              : '';
          return {
            message,
            ...(typeof detail.error_code === 'string' ? { errorCode: detail.error_code } : {}),
            ...(typeof detail.reason === 'string' ? { reason: detail.reason } : {}),
          };
        }
        if (typeof parsed.message === 'string') return { message: parsed.message };
        if (typeof parsed.error === 'string') return { message: parsed.error };
      }
    } catch {
      // Non-JSON body: fall through to the bounded raw text below.
    }
    return { message: text.slice(0, 300) };
  } catch (err) {
    console.debug('[tofu-plan] unreadable error body:', err);
    return { message: '' };
  }
};

const detailFromBody = async (res: Response): Promise<string> =>
  (await readErrorBody(res)).message;

const ensureOk = async (res: Response, subject: string): Promise<void> => {
  if (res.ok) return;
  const body = await readErrorBody(res);
  const reason = body.message || res.statusText || `HTTP ${res.status}`;
  throw new TofuPlanError(
    `${subject} failed (HTTP ${res.status}): ${reason}`,
    res.status,
    { ...(body.errorCode ? { errorCode: body.errorCode } : {}), ...(body.reason ? { reason: body.reason } : {}) }
  );
};

// ---------------------------------------------------------------------------
// Defensive normalisers (the backend already shapes these; we tolerate drift)
// ---------------------------------------------------------------------------

const asNumber = (value: unknown, fallback = 0): number =>
  typeof value === 'number' && Number.isFinite(value) ? value : fallback;

const asStringOrNull = (value: unknown): string | null =>
  typeof value === 'string' ? value : null;

const asStringArray = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];

const NORMAL_CATEGORIES: PlanCategory[] = ['add', 'change', 'destroy', 'noop', 'read', 'other'];

const normaliseCategory = (value: unknown): PlanCategory => {
  const candidate = typeof value === 'string' ? value : '';
  return (NORMAL_CATEGORIES as string[]).includes(candidate) ? (candidate as PlanCategory) : 'other';
};

const normaliseAttributeDiff = (value: unknown): PlanAttributeDiff => {
  const obj = value && typeof value === 'object' ? (value as Record<string, unknown>) : {};
  const updatedRaw = Array.isArray(obj.updated) ? obj.updated : [];
  const updated: PlanAttributeUpdate[] = updatedRaw
    .filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object')
    .map((row) => ({
      attribute: typeof row.attribute === 'string' ? row.attribute : '',
      before: typeof row.before === 'string' ? row.before : null,
      after: typeof row.after === 'string' ? row.after : null,
    }));
  return {
    added: asStringArray(obj.added),
    removed: asStringArray(obj.removed),
    updated,
    unchanged: asNumber(obj.unchanged, 0),
  };
};

const normaliseResource = (value: unknown): PlanResource | null => {
  if (!value || typeof value !== 'object') return null;
  const obj = value as Record<string, unknown>;
  const address = typeof obj.address === 'string' ? obj.address : '';
  if (!address) return null;
  return {
    address,
    type: asStringOrNull(obj.type),
    name: asStringOrNull(obj.name),
    provider_name: asStringOrNull(obj.provider_name),
    mode: typeof obj.mode === 'string' ? obj.mode : 'managed',
    actions: asStringArray(obj.actions),
    category: normaliseCategory(obj.category),
    attributes: normaliseAttributeDiff(obj.attributes),
  };
};

const normaliseSummary = (value: unknown): PlanResourceSummary => {
  const obj = value && typeof value === 'object' ? (value as Record<string, unknown>) : {};
  return {
    add: asNumber(obj.add),
    change: asNumber(obj.change),
    destroy: asNumber(obj.destroy),
    no_op: asNumber(obj.no_op),
    read: asNumber(obj.read),
    total: asNumber(obj.total),
  };
};

const normalisePlan = (value: unknown): PlanDocument | null => {
  if (!value || typeof value !== 'object') return null;
  const obj = value as Record<string, unknown>;
  const rawResources = Array.isArray(obj.resources) ? obj.resources : [];
  const resources = rawResources
    .map(normaliseResource)
    .filter((item): item is PlanResource => item !== null);
  const summarySource =
    obj.resource_summary && typeof obj.resource_summary === 'object'
      ? obj.resource_summary
      : {
          add: asNumber(obj.planned_add),
          change: asNumber(obj.planned_change),
          destroy: asNumber(obj.planned_destroy),
          no_op: 0,
          read: 0,
          total: resources.length,
        };
  return {
    format_version: asStringOrNull(obj.format_version),
    terraform_version: asStringOrNull(obj.terraform_version),
    timestamp: asStringOrNull(obj.timestamp),
    planned_add: asNumber(obj.planned_add),
    planned_change: asNumber(obj.planned_change),
    planned_destroy: asNumber(obj.planned_destroy),
    resource_summary: normaliseSummary(summarySource),
    resources,
    resources_truncated: obj.resources_truncated === true,
    output_changes: asNumber(obj.output_changes),
  };
};

// ---------------------------------------------------------------------------
// Config-preview normaliser (P2.2) — keep honest `status`/`detail` VERBATIM;
// coerce the success doc's numbers/arrays through the shared helpers.
// ---------------------------------------------------------------------------

const HONEST_STATUSES: readonly string[] = ['no_playbook', 'sim_disabled', 'error'];

const normaliseConfigPreview = (value: unknown): ConfigPreview => {
  if (!value || typeof value !== 'object') return null;
  const obj = value as Record<string, unknown>;
  if (typeof obj.status === 'string') {
    const honest: ConfigPreviewHonest = {
      status: HONEST_STATUSES.includes(obj.status) ? (obj.status as ConfigPreviewStatus) : obj.status,
      detail: typeof obj.detail === 'string' ? obj.detail : '',
      sha256: asStringOrNull(obj.sha256),
    };
    if (asStringOrNull(obj.tool) !== null) honest.tool = asStringOrNull(obj.tool);
    if (asStringOrNull(obj.namespace) !== null) honest.namespace = asStringOrNull(obj.namespace);
    return honest;
  }
  // Success document (backend guarantees `ok`; tolerate drift defensively).
  const exitCode = obj.exit_code;
  const normalized: ConfigPreviewDoc = {
    session_id: typeof obj.session_id === 'string' ? obj.session_id : '',
    tool: typeof obj.tool === 'string' ? obj.tool : '',
    mode: 'verify',
    argv: asStringArray(obj.argv),
    exit_code: typeof exitCode === 'number' && Number.isFinite(exitCode) ? exitCode : null,
    timed_out: obj.timed_out === true,
    ok: obj.ok === true,
    output_tail: typeof obj.output_tail === 'string' ? obj.output_tail : '',
    targets: asStringArray(obj.targets),
    profile: typeof obj.profile === 'string' ? obj.profile : '',
    node_topology: typeof obj.node_topology === 'string' ? obj.node_topology : '',
    fidelity: 'SIMULATED',
    inputs_digest: typeof obj.inputs_digest === 'string' ? obj.inputs_digest : '',
    generated_at: typeof obj.generated_at === 'string' ? obj.generated_at : '',
    sha256: typeof obj.sha256 === 'string' ? obj.sha256 : '',
  };
  // F4: pass the honesty note through VERBATIM when present and non-blank;
  // otherwise omit the key entirely (legacy/cached docs never carry it).
  if (typeof obj.note === 'string' && obj.note.trim() !== '') {
    normalized.note = obj.note;
  }
  return normalized;
};

// ---------------------------------------------------------------------------
// Readers
// ---------------------------------------------------------------------------

/**
 * Fetch the reviewable plan for a session.
 *
 * A 404 (no plan recorded yet) is surfaced as a {@link TofuPlanError} with
 * `status === 404` so callers can distinguish "run the plan stage first" from a
 * genuine failure. Any other non-2xx throws with the server's own detail.
 */
export async function getTofuPlan(
  sessionId: string,
  opts?: { force?: boolean }
): Promise<TofuPlanResponse> {
  const url = opts?.force ? `${baseUrl(sessionId)}/plan?force=1` : `${baseUrl(sessionId)}/plan`;
  const res = await authorize(url, { method: 'GET' });
  if (res.status === 404) {
    const detail = await detailFromBody(res);
    throw new TofuPlanError(
      detail || 'No plan recorded for this session; run the plan stage first.',
      404
    );
  }
  await ensureOk(res, 'tofu plan');
  let body: unknown = null;
  try {
    body = await res.json();
  } catch (err) {
    console.debug('[tofu-plan] unparsable plan body:', err);
  }
  const parsed = body && typeof body === 'object' ? (body as Record<string, unknown>) : {};

  // P2.2: composite envelopes carry the legacy per-key shape under `infra_plan`
  // plus `config_preview`; `approved` is the BOTH-halves bool at top level.
  // Legacy bodies never take this path and never gain the new keys.
  if (parsed.review_mode === 'composite') {
    const infra =
      parsed.infra_plan && typeof parsed.infra_plan === 'object'
        ? (parsed.infra_plan as Record<string, unknown>)
        : {};
    const plan = normalisePlan(infra.plan);
    const summaryRaw = infra.resource_summary;
    return {
      session_id: typeof parsed.session_id === 'string' ? parsed.session_id : sessionId,
      review_mode: 'composite',
      plan,
      resource_summary:
        summaryRaw && typeof summaryRaw === 'object'
          ? normaliseSummary(summaryRaw)
          : plan
          ? plan.resource_summary
          : null,
      plan_sha256: asStringOrNull(infra.plan_sha256),
      approved: parsed.approved === true,
      approval:
        infra.approval && typeof infra.approval === 'object'
          ? (infra.approval as PlanApproval)
          : null,
      artifacts:
        parsed.artifacts && typeof parsed.artifacts === 'object'
          ? (parsed.artifacts as TofuPlanResponse['artifacts'])
          : infra.artifacts && typeof infra.artifacts === 'object'
          ? (infra.artifacts as TofuPlanResponse['artifacts'])
          : {},
      config_preview: normaliseConfigPreview(parsed.config_preview),
    };
  }

  const plan = normalisePlan(parsed.plan);
  const summaryRaw = parsed.resource_summary;
  return {
    session_id: typeof parsed.session_id === 'string' ? parsed.session_id : sessionId,
    plan,
    resource_summary:
      summaryRaw && typeof summaryRaw === 'object'
        ? normaliseSummary(summaryRaw)
        : plan
        ? plan.resource_summary
        : null,
    plan_sha256: asStringOrNull(parsed.plan_sha256),
    approved: parsed.approved === true,
    approval:
      parsed.approval && typeof parsed.approval === 'object'
        ? (parsed.approval as PlanApproval)
        : null,
    artifacts:
      parsed.artifacts && typeof parsed.artifacts === 'object'
        ? (parsed.artifacts as TofuPlanResponse['artifacts'])
        : {},
  };
}

/**
 * Record a human approval binding the session to the current plan sha256.
 *
 * A 409 (no plan to approve) propagates as a {@link TofuPlanError} with
 * `status === 409` carrying the server reason.
 */
export async function approveTofuPlan(
  sessionId: string,
  comment?: string
): Promise<ApprovePlanResult> {
  const body = comment && comment.trim() ? { comment: comment.trim() } : {};
  const res = await authorize(`${baseUrl(sessionId)}/plan/approve`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  await ensureOk(res, 'tofu plan approval');
  let parsed: Record<string, unknown> = {};
  try {
    const json = (await res.json()) as unknown;
    if (json && typeof json === 'object') parsed = json as Record<string, unknown>;
  } catch (err) {
    console.debug('[tofu-plan] unparsable approve body:', err);
  }
  const result: ApprovePlanResult = {
    session_id: typeof parsed.session_id === 'string' ? parsed.session_id : sessionId,
    approved: parsed.approved === true,
    plan_sha256: asStringOrNull(parsed.plan_sha256),
    approval:
      parsed.approval && typeof parsed.approval === 'object'
        ? (parsed.approval as PlanApproval)
        : null,
  };
  // P2.2: composite approvals stamp both halves — additive fields only.
  if (parsed.composite === true) result.composite = true;
  if ('config_preview_sha256' in parsed) {
    result.config_preview_sha256 = asStringOrNull(parsed.config_preview_sha256);
  }
  return result;
}

/** Withdraw a previously granted plan approval (apply returns to 409). */
export async function revokeTofuPlan(sessionId: string): Promise<RevokePlanResult> {
  const res = await authorize(`${baseUrl(sessionId)}/plan/revoke`, { method: 'POST' });
  await ensureOk(res, 'tofu plan revoke');
  let parsed: Record<string, unknown> = {};
  try {
    const json = (await res.json()) as unknown;
    if (json && typeof json === 'object') parsed = json as Record<string, unknown>;
  } catch (err) {
    console.debug('[tofu-plan] unparsable revoke body:', err);
  }
  return {
    session_id: typeof parsed.session_id === 'string' ? parsed.session_id : sessionId,
    approved: parsed.approved === true,
    revoked: parsed.revoked === true,
  };
}

const tofuPlanService = {
  getTofuPlan,
  approveTofuPlan,
  revokeTofuPlan,
};

export default tofuPlanService;