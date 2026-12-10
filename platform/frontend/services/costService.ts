// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for the pricing / cost-assumption endpoints (EVOLUTION-PLAN F3.5).
 *
 * Contract consumed here (implemented server-side by `routers/cost.py`):
 *   POST /api/cost/estimate                 -> { breakdown, total_monthly_usd, coverage,
 *                                                prices_as_of, source, ... }
 *   GET  /api/cost/prices-status            -> { snapshots, seed_active, coverage, notes }
 *   GET  /api/cost/assumptions?project_id=  -> { values, defaults, persisted, note }
 *   PUT  /api/cost/assumptions              -> { values, persisted, written, note }
 *   GET  /api/cost/budget-status?project_id=-> budget posture for a project (when served)
 *
 * FAIL-CLOSED ACCOUNTING IS THE WHOLE POINT OF THIS MODULE
 * -------------------------------------------------------
 * A resource with no catalogue term comes back with `price_status: "unknown_price"`
 * and `monthly_usd: null`. It contributes NOTHING to `total_monthly_usd` and is
 * counted under `coverage.unknown`. Clients must render that as "unknown", never as
 * "$0" - a silently-zeroed row is a lie about somebody's invoice.
 *
 * Money travels as STRINGS from the backend (`"7.5920"` survives the trip intact);
 * {@link toAmount} converts defensively for arithmetic/display.
 *
 * Like its Architect sibling, every request funnels through the module-private
 * `http` slot, swappable in tests via `__setFetchImpl`.
 */
import { API_BASE } from '../apiBase';
import { getAuthHeaders } from './authHeaders';

/** Region assumed by the backend when a resource declares none. */
export const DEFAULT_COST_REGION = 'us-east-1';

// ---------------------------------------------------------------------------
// Transport seam (injectable so tests never touch the network)
// ---------------------------------------------------------------------------

/** Minimal shape of a fetch-like callable this module drives. */
export type HttpCall = (url: string, init?: RequestInit) => Promise<Response>;

const safeAuthHeaders = (): Record<string, string> => {
  try {
    return getAuthHeaders();
  } catch (err) {
    console.debug('[cost-service] no usable auth token:', err);
    return {};
  }
};

const defaultHttp: HttpCall = (url, init) =>
  fetch(url, {
    ...init,
    headers: { ...safeAuthHeaders(), ...((init?.headers as Record<string, string>) || {}) },
  });

let httpImpl: HttpCall = defaultHttp;

/** Swap the transport (test hook). Nullish restores the real fetch implementation. */
export function __setFetchImpl(impl: HttpCall | null | undefined): void {
  httpImpl = impl || defaultHttp;
}

/** Read back the active transport. */
export function __getFetchImpl(): HttpCall {
  return httpImpl;
}

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

/** Failure carrying the HTTP status (`0` meaning "never reached the server"). */
export class CostApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = 'CostApiError';
    this.status = status;
  }
}

// ---------------------------------------------------------------------------
// Types (mirror routers/cost.py + services/pricing/service.py)
// ---------------------------------------------------------------------------

export type PriceStatus = 'known' | 'unknown_price' | (string & {});

export interface CostQuote {
  /** Fixed-precision STRING, or null when the catalogue had no term. */
  monthly_usd: string | number | null;
  price_status: PriceStatus | string | null;
  confidence?: string | null;
  prices_as_of?: string | null;
  service_code?: string | null;
  note?: string | null;
}

export interface CostSpec {
  service?: string | null;
  region?: string | null;
  usage_type?: string | null;
  instance_type?: string | null;
  note?: string | null;
  [extra: string]: unknown;
}

export interface CostSkippedRow {
  address?: string | null;
  resource_type?: string | null;
  actions?: string[];
  reason?: string | null;
}

/**
 * One priced (or knowingly-unpriced) line. Plan-derived rows carry `address` +
 * `resource_type`; spec-driven rows carry only `spec`. Both shapes are tolerated.
 */
export interface CostBreakdownRow {
  address?: string | null;
  resource_type?: string | null;
  actions?: string[];
  spec?: CostSpec | null;
  quote?: CostQuote | null;
  /** Convenience copies some builds flatten onto the row itself. */
  monthly_usd?: string | number | null;
  price_status?: string | null;
  confidence?: string | null;
  [extra: string]: unknown;
}

export interface CostCoverage {
  priced: number;
  unknown: number;
}

export interface CostEstimateResponse {
  breakdown: CostBreakdownRow[];
  /** Sum of PRICED rows only - unknown rows contribute nothing. */
  total_monthly_usd: string | number | null;
  coverage: CostCoverage;
  prices_as_of: string | null;
  source?: string | null;
  snapshot_id?: string | null;
  resolver_coverage?: Record<string, unknown> | null;
  plan_format?: string | null;
  skipped?: CostSkippedRow[];
  prices_source?: string | null;
  price_source_detail?: string | null;
  assumptions?: Record<string, unknown> | null;
}

export interface CostSnapshotRow {
  service_code?: string | null;
  usage_type?: string | null;
  rate?: string | number | null;
  unit?: string | null;
  source?: string | null;
  prices_as_of?: string | null;
  [extra: string]: unknown;
}

export interface PricesStatusResponse {
  snapshots: CostSnapshotRow[];
  seed_active: boolean;
  coverage?: Record<string, unknown> | null;
  db_connected: boolean;
  notes: string[];
}

export interface AssumptionRow {
  key: string;
  value: unknown;
}

export interface AssumptionsResponse {
  project_id: string;
  assumptions: AssumptionRow[];
  values: Record<string, unknown>;
  defaults?: Record<string, unknown>;
  effective?: Record<string, unknown>;
  override_keys?: string[];
  persisted: boolean;
  written?: number | null;
  note?: string | null;
}

export interface BudgetStatusResponse {
  project_id?: string | null;
  budget_usd?: string | number | null;
  spent_usd?: string | number | null;
  period?: string | null;
  percent_used?: string | number | null;
  exceeded?: boolean;
  note?: string | null;
  [extra: string]: unknown;
}

export interface EstimateInput {
  projectId?: string | null;
  region?: string | null;
  planJson?: Record<string, unknown> | null;
  specs?: Array<Record<string, unknown>> | null;
}

// ---------------------------------------------------------------------------
// Transport helpers
// ---------------------------------------------------------------------------

const detailFromBody = async (res: Response): Promise<string> => {
  try {
    const text = await res.text();
    if (!text) return '';
    try {
      const parsed = JSON.parse(text) as { detail?: unknown; message?: unknown; errors?: unknown };
      if (parsed && typeof parsed === 'object') {
        if (Array.isArray(parsed.errors)) return parsed.errors.join('; ');
        if (typeof parsed.detail === 'string') return parsed.detail;
        if (parsed.detail && typeof parsed.detail === 'object') {
          const nested = parsed.detail as { message?: unknown };
          if (typeof nested.message === 'string') return nested.message;
        }
        if (typeof parsed.message === 'string') return parsed.message;
      }
    } catch {
      // Non-JSON body: fall through to the bounded raw text below.
    }
    return text.slice(0, 300);
  } catch (err) {
    console.debug('[cost-service] unreadable error body:', err);
    return '';
  }
};

const readJson = async (res: Response): Promise<Record<string, unknown>> => {
  try {
    const parsed = (await res.json()) as unknown;
    return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
  } catch (err) {
    console.debug('[cost-service] unparsable body:', err);
    return {};
  }
};

async function request<T>(path: string, init: RequestInit, subject: string): Promise<T> {
  const url = `${API_BASE}${path}`;
  let res: Response;
  try {
    res = await httpImpl(url, init);
  } catch (err) {
    const reason = err instanceof Error ? err.message : String(err);
    throw new CostApiError(`${subject} could not reach the pricing service: ${reason}`, 0);
  }
  if (!res.ok) {
    const detail = await detailFromBody(res);
    const reason = detail || res.statusText || `HTTP ${res.status}`;
    throw new CostApiError(`${subject} failed (HTTP ${res.status}): ${reason}`, res.status);
  }
  return (await readJson(res)) as T;
}

// ---------------------------------------------------------------------------
// Small public helpers (shared by the panels that render money)
// ---------------------------------------------------------------------------

/** Coerce a wire money value into a finite number, or null when unknowable. */
export function toAmount(value: unknown): number | null {
  if (typeof value === 'boolean' || value === null || value === undefined || value === '') return null;
  const num = typeof value === 'number' ? value : Number(String(value));
  return Number.isFinite(num) ? num : null;
}

const asRecord = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};

const asStringArray = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];

// ---------------------------------------------------------------------------
// Endpoints
// ---------------------------------------------------------------------------

/**
 * Monthly estimate for EITHER an explicit spec list OR a tofu plan document.
 * Sending both (or neither) is refused by the backend, so the body is assembled
 * accordingly rather than guessed at.
 */
export async function estimate(input: EstimateInput): Promise<CostEstimateResponse> {
  const body: Record<string, unknown> = { region: input.region || DEFAULT_COST_REGION };
  if (input.projectId) body.project_id = String(input.projectId);
  if (input.planJson) body.plan_json = input.planJson;
  if (input.specs) body.specs = input.specs;

  const payload = await request<Record<string, unknown>>(
    '/api/cost/estimate',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    },
    'cost estimate'
  );

  const coverage = asRecord(payload.coverage);
  const breakdown = Array.isArray(payload.breakdown)
    ? payload.breakdown.map((row) => asRecord(row))
    : [];

  return {
    ...payload,
    breakdown: breakdown as CostBreakdownRow[],
    total_monthly_usd:
      typeof payload.total_monthly_usd === 'string' || typeof payload.total_monthly_usd === 'number'
        ? (payload.total_monthly_usd as string | number)
        : null,
    coverage: {
      priced: typeof coverage.priced === 'number' ? coverage.priced : 0,
      unknown: typeof coverage.unknown === 'number' ? coverage.unknown : 0,
    },
    prices_as_of: typeof payload.prices_as_of === 'string' ? payload.prices_as_of : null,
    skipped: Array.isArray(payload.skipped) ? (payload.skipped as CostSkippedRow[]) : [],
  };
}

/** Where today's price figures come from, and how wide the coverage is. */
export async function pricesStatus(): Promise<PricesStatusResponse> {
  const payload = await request<Record<string, unknown>>(
    '/api/cost/prices-status',
    { method: 'GET' },
    'price status'
  );
  return {
    snapshots: (Array.isArray(payload.snapshots) ? payload.snapshots : []) as CostSnapshotRow[],
    seed_active: payload.seed_active === true,
    coverage: (payload.coverage as Record<string, unknown> | undefined) ?? null,
    db_connected: payload.db_connected === true,
    notes: asStringArray(payload.notes),
  };
}

/** Effective usage assumptions for one project (pin overrides over defaults). */
export async function getAssumptions(projectId: string): Promise<AssumptionsResponse> {
  const pid = String(projectId || '');
  if (!pid) throw new CostApiError("A project id is required to read cost assumptions.", 0);
  const payload = await request<Record<string, unknown>>(
    `/api/cost/assumptions?project_id=${encodeURIComponent(pid)}`,
    { method: 'GET' },
    'cost assumptions'
  );
  return {
    ...payload,
    project_id: typeof payload.project_id === 'string' ? payload.project_id : pid,
    assumptions: (Array.isArray(payload.assumptions) ? payload.assumptions : []) as AssumptionRow[],
    values: asRecord(payload.values) as Record<string, unknown>,
    persisted: payload.persisted === true,
    note: typeof payload.note === 'string' ? payload.note : null,
  };
}

/** Pin usage assumptions for one project. */
export async function putAssumptions(
  projectId: string,
  assumptions: Record<string, unknown>
): Promise<AssumptionsResponse> {
  const pid = String(projectId || '');
  if (!pid) throw new CostApiError("A project id is required to save cost assumptions.", 0);
  const payload = await request<Record<string, unknown>>(
    '/api/cost/assumptions',
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ project_id: pid, assumptions: assumptions || {} }),
    },
    'cost assumptions'
  );
  return {
    ...payload,
    project_id: typeof payload.project_id === 'string' ? payload.project_id : pid,
    assumptions: (Array.isArray(payload.assumptions) ? payload.assumptions : []) as AssumptionRow[],
    values: asRecord(payload.values) as Record<string, unknown>,
    persisted: payload.persisted === true,
    note: typeof payload.note === 'string' ? payload.note : null,
  };
}

/**
 * Budget posture for a project. Older/back-end-less deployments simply do not
 * serve this route, in which case the 404 propagates as a {@link CostApiError}
 * and the caller decides whether a missing budget is worth a red banner.
 */
export async function budgetStatus(projectId: string): Promise<BudgetStatusResponse> {
  const pid = String(projectId || '');
  if (!pid) throw new CostApiError('A project id is required to read budget status.', 0);
  const payload = await request<Record<string, unknown>>(
    `/api/cost/budget-status?project_id=${encodeURIComponent(pid)}`,
    { method: 'GET' },
    'budget status'
  );
  return { ...payload } as BudgetStatusResponse;
}

const costService = {
  estimate,
  pricesStatus,
  getAssumptions,
  putAssumptions,
  budgetStatus,
  toAmount,
  CostApiError,
  __setFetchImpl,
  __getFetchImpl,
};

export default costService;
