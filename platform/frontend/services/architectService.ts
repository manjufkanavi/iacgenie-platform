// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for the Architect stage endpoints (EVOLUTION-PLAN F3.5).
 *
 * Contract consumed here (implemented server-side by `routers/architect.py`):
 *   GET  /api/architect/recipes                       -> { recipes, summary, count }
 *   POST /api/architect/sessions                     -> proposal (intent + options)
 *   GET  /api/architect/sessions/<sid>               -> one proposal
 *   GET  /api/architect/sessions/<sid>/options       -> { session_id, status, intent, options, count }
 *   POST /api/architect/sessions/<sid>/select        -> { session_id, option_id, status, files, ... }
 *
 * HOUSE RULES OBSERVED HERE
 * -------------------------
 * - Base URL comes from the shared `apiBase` helper; nothing concatenates a
 *   hardcoded host.
 * - Credentials ride along as a bearer token exactly like every sibling service
 *   (`authHeaders.getAuthHeaders`), but the lookup is DEFENSIVE: an unauthenticated
 *   visitor must still be able to import this module (unit tests included) and see
 *   the request go out unauthorised rather than explode during module evaluation.
 * - Non-2xx throws {@link ArchitectApiError} carrying `status`, so a caller can tell
 *   "session vanished" (404) apart from "the catalog is broken" (500). Guessing from
 *   a swallowed error string is how a UI ends up showing an empty proposal as real.
 * - EVERY call funnels through the module-private `http` slot. Production keeps the
 *   real fetch-backed implementation; tests swap it with `__setFetchImpl` and thereby
 *   assert URLs, verbs and JSON bodies without ever opening a socket.
 *
 * HONESTY FLAGS ARE PASSED THROUGH UNTOUCHED
 * ------------------------------------------
 * `persisted: false` (no database configured -> proposals live in a process cache)
 * reaches the caller verbatim. The UI owes the reviewer a warning, not a smiley face.
 */
import { API_BASE } from '../apiBase';
import { getAuthHeaders } from './authHeaders';

// ---------------------------------------------------------------------------
// Transport seam (injectable so tests never touch the network)
// ---------------------------------------------------------------------------

/** Minimal shape of a fetch-like callable this module drives. */
export type HttpCall = (url: string, init?: RequestInit) => Promise<Response>;

/** Bearer headers when a token exists, otherwise nothing (never throws). */
const safeAuthHeaders = (): Record<string, string> => {
  try {
    return getAuthHeaders();
  } catch (err) {
    console.debug('[architect-service] no usable auth token:', err);
    return {};
  }
};

const defaultHttp: HttpCall = (url, init) =>
  fetch(url, {
    ...init,
    headers: { ...safeAuthHeaders(), ...((init?.headers as Record<string, string>) || {}) },
  });

let httpImpl: HttpCall = defaultHttp;

/**
 * Swap the transport (test hook). Passing `null`/`undefined` restores the real
 * fetch-backed implementation, so a suite cannot leak a stub into production code.
 */
export function __setFetchImpl(impl: HttpCall | null | undefined): void {
  httpImpl = impl || defaultHttp;
}

/** Read back the active transport (lets a test prove it restored the default). */
export function __getFetchImpl(): HttpCall {
  return httpImpl;
}

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

/** Failure carrying the HTTP status (`0` meaning "never reached the server"). */
export class ArchitectApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = 'ArchitectApiError';
    this.status = status;
  }
}

// ---------------------------------------------------------------------------
// Types (mirror routers/architect.py + services/architect/agent.py)
// ---------------------------------------------------------------------------

export type ArchitectConfidence = 'high' | 'medium' | 'low' | (string & {});

export interface RecipeVariant {
  key: string;
  title: string;
  badges: string[];
  notes: string;
}

export interface RecipeParamSchemaEntry {
  type?: string;
  required?: boolean;
  default?: unknown;
  enum?: unknown[];
  description?: string;
  [extra: string]: unknown;
}

export interface Recipe {
  slug: string;
  intent_class: string;
  title: string;
  description: string;
  param_schema: Record<string, RecipeParamSchemaEntry>;
  variants: RecipeVariant[];
  template_files: string[];
}

export interface RecipesResponse {
  recipes: Recipe[];
  summary?: Record<string, unknown> | null;
  count?: number | null;
}

export interface ArchitectValidation {
  valid: boolean;
  checks?: string[];
  problems?: string[];
}

/** One computed saving opportunity attached to an option (services/pricing/levers). */
export interface CostLever {
  id?: string | null;
  title?: string | null;
  estimated_savings_usd_monthly?: number | null;
  basis?: string | null;
  confidence?: string | null;
}

export interface ArchitectCostBreakdown {
  /** Pricing-service documents nest the quote under `spec`/`quote`. */
  spec?: Record<string, unknown> | null;
  quote?: Record<string, unknown> | null;
  /** Some builds ship an explicit row list instead. */
  rows?: Array<Record<string, unknown>> | null;
  [driver: string]: unknown;
}

export interface ArchitectOption {
  id: string;
  session_id?: string | null;
  rank?: number | null;
  recipe_slug: string;
  variant_key: string;
  title: string;
  recipe_title?: string | null;
  badges: string[];
  est_monthly_usd: number | null;
  est_annual_usd: number | null;
  cost_breakdown: ArchitectCostBreakdown | null;
  levers: CostLever[];
  confidence: ArchitectConfidence;
  params: Record<string, unknown>;
  validation: ArchitectValidation;
  /** Reviewer-facing caveat (why a price is missing, why a card is degraded). */
  note?: string | null;
  fit_score?: number | null;
  files_count?: number | null;
  selected_at?: string | null;
  prices_as_of?: string | null;
  [extra: string]: unknown;
}

export interface ProposalResponse {
  session_id: string;
  status: string;
  intent?: string | null;
  intent_confidence?: number | null;
  intent_source?: string | null;
  prompt?: string | null;
  project_id?: string | null;
  created_at?: string | null;
  options: ArchitectOption[];
  count?: number | null;
  /** False whenever nothing was durably written - surface it, do not hide it. */
  persisted?: boolean;
  artifact_store?: string | null;
  prices_as_of?: string | null;
  note?: string | null;
}

export interface SessionOptionsResponse {
  session_id: string;
  status?: string | null;
  intent?: string | null;
  options: ArchitectOption[];
  count?: number | null;
}

export interface SelectedOptionResponse {
  session_id: string;
  option_id: string;
  status: string;
  project_id?: string | null;
  recipe_slug?: string | null;
  variant_key?: string | null;
  title?: string | null;
  badges?: string[];
  params?: Record<string, unknown>;
  files?: Record<string, string>;
  files_count?: number | null;
  validation?: ArchitectValidation;
  est_monthly_usd?: number | null;
  confidence?: ArchitectConfidence | null;
  selected_at?: string | null;
  persisted?: boolean;
  artifacts_available?: boolean;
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
    console.debug('[architect-service] unreadable error body:', err);
    return '';
  }
};

const readJson = async (res: Response): Promise<Record<string, unknown>> => {
  try {
    const parsed = (await res.json()) as unknown;
    return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
  } catch (err) {
    console.debug('[architect-service] unparsable body:', err);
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
    throw new ArchitectApiError(`${subject} could not reach the Architect service: ${reason}`, 0);
  }
  if (!res.ok) {
    const detail = await detailFromBody(res);
    const reason = detail || res.statusText || `HTTP ${res.status}`;
    throw new ArchitectApiError(`${subject} failed (HTTP ${res.status}): ${reason}`, res.status);
  }
  return (await readJson(res)) as T;
}

const jsonPost = (body: Record<string, unknown>): RequestInit => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
});

// ---------------------------------------------------------------------------
// Defensive normalisers (the backend already shapes these; we tolerate drift)
// ---------------------------------------------------------------------------

const asNullableNumber = (value: unknown): number | null => {
  if (typeof value === 'boolean' || value === null || value === undefined || value === '') return null;
  const num = typeof value === 'number' ? value : Number(String(value));
  return Number.isFinite(num) ? num : null;
};

const asStringArray = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];

const asRecord = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};

/** Turn one wire option into a UI-ready {@link ArchitectOption}. */
export function normaliseOption(raw: unknown): ArchitectOption {
  const source = asRecord(raw);
  const validation = asRecord(source.validation);
  const levers = Array.isArray(source.levers)
    ? source.levers.map((entry) => asRecord(entry)).filter(Boolean)
    : [];
  const breakdownRaw = source.cost_breakdown;
  const breakdown =
    breakdownRaw && typeof breakdownRaw === 'object'
      ? (breakdownRaw as ArchitectCostBreakdown)
      : null;
  const confidence = typeof source.confidence === 'string' ? source.confidence : 'low';

  return {
    ...source,
    id: typeof source.id === 'string' ? source.id : '',
    session_id: typeof source.session_id === 'string' ? source.session_id : null,
    rank: asNullableNumber(source.rank),
    recipe_slug: typeof source.recipe_slug === 'string' ? source.recipe_slug : '',
    variant_key: typeof source.variant_key === 'string' ? source.variant_key : '',
    title: typeof source.title === 'string' && source.title ? source.title : 'Untitled design',
    recipe_title: typeof source.recipe_title === 'string' ? source.recipe_title : null,
    badges: asStringArray(source.badges),
    est_monthly_usd: asNullableNumber(source.est_monthly_usd),
    est_annual_usd: asNullableNumber(source.est_annual_usd),
    cost_breakdown: breakdown,
    levers: levers as CostLever[],
    confidence,
    params: asRecord(source.params),
    validation: {
      valid: validation.valid === true,
      checks: asStringArray(validation.checks),
      problems: asStringArray(validation.problems),
    },
    note: typeof source.note === 'string' ? source.note : null,
    fit_score: asNullableNumber(source.fit_score),
    files_count: asNullableNumber(source.files_count),
    selected_at: typeof source.selected_at === 'string' ? source.selected_at : null,
    prices_as_of: typeof source.prices_as_of === 'string' ? source.prices_as_of : null,
  };
}

const asOptionList = (value: unknown): ArchitectOption[] =>
  Array.isArray(value) ? value.map(normaliseOption) : [];

const asRecipeList = (value: unknown): Recipe[] =>
  Array.isArray(value)
    ? value.map((entry) => {
        const source = asRecord(entry);
        return {
          ...source,
          slug: typeof source.slug === 'string' ? source.slug : '',
          intent_class: typeof source.intent_class === 'string' ? source.intent_class : '',
          title: typeof source.title === 'string' ? source.title : '',
          description: typeof source.description === 'string' ? source.description : '',
          param_schema: asRecord(source.param_schema) as Record<string, RecipeParamSchemaEntry>,
          variants: Array.isArray(source.variants)
            ? source.variants.map((variant) => {
                const item = asRecord(variant);
                return {
                  key: typeof item.key === 'string' ? item.key : '',
                  title: typeof item.title === 'string' ? item.title : '',
                  badges: asStringArray(item.badges),
                  notes: typeof item.notes === 'string' ? item.notes : '',
                };
              })
            : [],
          template_files: asStringArray(source.template_files),
        } as Recipe;
      })
    : [];

// ---------------------------------------------------------------------------
// Endpoints
// ---------------------------------------------------------------------------

/** Every curated recipe: intents, parameter contracts, variant menus. */
export async function listRecipes(): Promise<Recipe[]> {
  const payload = await request<RecipesResponse>('/api/architect/recipes', { method: 'GET' }, 'recipe catalog');
  return asRecipeList(payload.recipes);
}

/** Run the Architect agent over a prompt and return the whole proposal. */
export async function createArchitectSession(
  projectId: string,
  prompt: string,
  createdBy?: string
): Promise<ProposalResponse> {
  const trimmed = String(prompt || '').trim();
  if (!trimmed) {
    throw new ArchitectApiError('A prompt is required before asking for designs.', 0);
  }
  const body: Record<string, unknown> = {
    project_id: String(projectId || ''),
    prompt: trimmed,
  };
  if (createdBy) body.created_by = createdBy;

  const payload = await request<Record<string, unknown>>(
    '/api/architect/sessions',
    jsonPost(body),
    'design proposal'
  );
  return {
    ...payload,
    session_id: typeof payload.session_id === 'string' ? payload.session_id : '',
    status: typeof payload.status === 'string' ? payload.status : 'proposed',
    options: asOptionList(payload.options),
  } as ProposalResponse;
}

/** One proposal session with its options (404 surfaces as an ArchitectApiError). */
export async function getSession(sessionId: string): Promise<ProposalResponse> {
  const payload = await request<Record<string, unknown>>(
    `/api/architect/sessions/${encodeURIComponent(sessionId)}`,
    { method: 'GET' },
    'architect session'
  );
  return {
    ...payload,
    session_id:
      typeof payload.session_id === 'string' ? payload.session_id : String(sessionId || ''),
    status: typeof payload.status === 'string' ? payload.status : 'proposed',
    options: asOptionList(payload.options),
  } as ProposalResponse;
}

/** Options alone - the data source behind the comparison grid. */
export async function getOptionList(sessionId: string): Promise<SessionOptionsResponse> {
  const payload = await request<Record<string, unknown>>(
    `/api/architect/sessions/${encodeURIComponent(sessionId)}/options`,
    { method: 'GET' },
    'architect options'
  );
  return {
    session_id:
      typeof payload.session_id === 'string' ? payload.session_id : String(sessionId || ''),
    status: typeof payload.status === 'string' ? payload.status : null,
    intent: typeof payload.intent === 'string' ? payload.intent : null,
    options: asOptionList(payload.options),
    count: asNullableNumber(payload.count),
  };
}

/** Commit to one option; the reply feeds the Generator downstream. */
export async function selectOption(
  sessionId: string,
  optionId: string
): Promise<SelectedOptionResponse> {
  const payload = await request<Record<string, unknown>>(
    `/api/architect/sessions/${encodeURIComponent(sessionId)}/select`,
    jsonPost({ option_id: String(optionId || '') }),
    'option selection'
  );
  return {
    ...payload,
    session_id:
      typeof payload.session_id === 'string' ? payload.session_id : String(sessionId || ''),
    option_id:
      typeof payload.option_id === 'string' ? payload.option_id : String(optionId || ''),
    status: typeof payload.status === 'string' ? payload.status : 'selected',
  } as SelectedOptionResponse;
}

const architectService = {
  listRecipes,
  createArchitectSession,
  getSession,
  getOptionList,
  selectOption,
  ArchitectApiError,
  __setFetchImpl,
  __getFetchImpl,
};

export default architectService;
