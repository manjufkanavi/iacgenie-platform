// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for the drift lane (EVOLUTION-PLAN §F2.5–F2.8).
 *
 * Contract consumed here (implemented server-side by `routers/drift.py`):
 *   GET  /api/drift/events?...                    -> { items, total }
 *   GET  /api/drift/events/<id>                   -> one event
 *   GET  /api/drift/events/<id>/diff              -> { event_id, resource_address, action, severity, attribute_diff, parsed }
 *   POST /api/drift/events/<id>/ack               -> the triaged event
 *   POST /api/drift/events/<id>/snooze { hours }  -> the triaged event
 *   POST /api/drift/events/<id>/resolve { note }  -> the triaged event
 *   POST /api/drift/events/<id>/accept { note }         -> the accepted event (closes like resolve)
 *   POST /api/drift/scans { workspace_id|all }    -> 202 { enqueued, queue }
 *   GET  /api/drift/scans?...                     -> { items, total }
 *   POST /api/drift/shadow-infra/scan             -> 202 { queued, snapshot_id, queue }
 *   GET  /api/drift/shadow-infra/history          -> { snapshots, total }  (NOTE: `snapshots`, not `items`)
 *   GET  /api/drift/events/summary?...                 -> { total, severity_counts, status_counts, awaiting_approval_count, fixes_applied_this_week }
 *   GET  /api/drift/workspaces?project_id=             -> { items: [{workspace_id, event_count, last_detected_at}], total }
 *
 * FETCH IDIOM: identical to `services/cmService.ts` — `API_BASE` from `../apiBase`,
 * bearer headers from `./authHeaders`, and a thrown `Error` carrying the server's
 * `detail.message` when the backend refuses. The backend answers structured
 * `{error, message, code}` envelopes, so surfacing `message` keeps the user-facing
 * sentence the one a human wrote.
 *
 * HONESTY RULES CARRIED OVER
 * --------------------------
 * - This client FAILS LOUDLY. A non-2xx throws; there is no empty-array
 *   masquerading as "nothing drifted", because an unreadable inbox and a calm one
 *   are different facts and the UI must be able to tell them apart.
 * - `effective_status` is passed through UNTOUCHED. A snooze expires by arithmetic
 *   on the SERVER, and a client that rebadges from the stored `status` will show
 *   stale triangles. Render the effective one.
 * - Arrays in filters are joined with commas (the backend accepts repeatable OR
 *   comma-separated params); scalars are sent verbatim and CLAMPING IS LEFT TO THE
 *   SERVER, which owns the 1..200 bounds — duplicating them here would let the two
 *   disagree silently.
 */
import { API_BASE } from '../apiBase';
import { getAuthHeaders } from './authHeaders';
import type { RemediationProposal } from './remediationService';

export type DriftSeverity = 'low' | 'medium' | 'high' | 'critical';

export type DriftSource = 'tofu' | 'chef' | 'puppet' | 'ansible' | 'cm';

export type DriftStatus = 'open' | 'acknowledged' | 'snoozed' | 'resolved' | 'accepted';

/** One attribute that moved, exactly as the normalizer stored it (strings raw). */
export interface DriftAttributeDiff {
  attribute: string;
  before: unknown;
  after: unknown;
}

export interface DriftEvent {
  id: string;
  workspace_id: string;
  project_id: string | null;
  source: DriftSource | string;
  scan_id: string | null;
  /** NULL means AGGREGATE: something differed and attribution failed. */
  resource_address: string | null;
  action: string | null;
  attribute_diff: DriftAttributeDiff[] | null;
  severity: DriftSeverity | string;
  /** Stored state — the ledger's fact. */
  status: string;
  /** Stored state corrected for elapsed snooze time. BADGE THIS ONE. */
  effective_status: string;
  detected_at: string;
  created_at: string;
  updated_at: string;
  acknowledged_by?: string | null;
  acknowledged_at?: string | null;
  snoozed_until?: string | null;
  resolved_by?: string | null;
  resolved_at?: string | null;
  resolution_note?: string | null;
  /** TRUE for a chef why-run ANNOUNCEMENT (simulation), FALSE for proved drift. */
  advisory_only: boolean;
  /** Layer axis: 'a' (terraform/tofu lane) or 'b' (configuration management). */
  layer?: string | null;
  /** Host the drift was observed on (CM lane); nullable on the tofu lane. */
  host?: string | null;
  /** Human-readable diff/detail text when the producer supplies one. */
  detail?: string | null;
  /** Card P4.2: which CM component this event correlates to. NULL for every
   * Layer A (tofu) row and every pre-P4.1 row - a MEANINGFUL state. */
  component_id?: string | null;
  /** Card P4.2: canonical {base_resource_address: [host identities]} mapping
   * snapshot at configure time; null = nothing was derivable, never invented. */
  target_refs?: Record<string, string[]> | null;
  /** Card P4.2: LIST responses only - set when an infra (Layer A) drift was
   * detected shortly before on a resource this event targets. Absent/null on
   * detail/triage payloads, hence optional here. */
  causal_annotation?: DriftCausalAnnotation | null;
}

/**
 * Card P4.2 - deterministic, backend-only derivation (no LLM): a Layer B
 * config-drift event annotated because a Layer A (OpenTofu) event replaced or
 * resized one of its target resources within `window_hours` BEFORE it was
 * detected (probe clock). Pure metadata - it never reorders or removes events.
 */
export interface DriftCausalAnnotation {
  kind: 'infra_caused_config_drift' | string;
  label: string;
  /** The matched `target_refs` key (the base resource address). */
  target_ref: string;
  infra_event_id: string;
  infra_resource_address: string;
  infra_detected_at: string;
  window_hours: number;
}

/** Card P4.2 - one component's slice of the page: infra lane + config lane. */
export interface DriftComponentGroup {
  component_id: string;
  project_id: string | null;
  /** len(infra_events) + len(config_events). */
  event_count: number;
  infra_events: DriftEvent[];
  config_events: DriftEvent[];
}

/** Body of PATCH /api/drift/events/<id> (sibling card t_c9124b1c contract). */
export interface DriftEventUpdate {
  status: 'waived' | 'dismissed';
  /** ISO-8601 expiry for a waiver; omitted for dismissals. */
  waiver_expiry?: string;
  justification?: string;
}

/** Response of POST /api/cm/<pid>/remediate (sibling card t_c9124b1c contract). */
export interface DriftRemediateResult {
  run_id: string;
  accepted: boolean;
}

export interface DriftEventDiff {
  event_id: string;
  resource_address: string | null;
  action: string | null;
  severity: string;
  attribute_diff: DriftAttributeDiff[] | null;
  /** FALSE => aggregate event: re-run a scan rather than concluding "no changes". */
  parsed: boolean;
}

export interface DriftEventFilters {
  workspace_id?: string;
  project_id?: string;
  source?: string;
  /** Multi-select; serialized as a comma list. */
  severity?: string[];
  status?: string[];
  resource_address?: string;
  since?: string;
  until?: string;
  limit?: number;
  offset?: number;
}

export interface DriftEventPage {
  items: DriftEvent[];
  /** Reflects the FILTERS, not the page — paginate without recounting. */
  total: number;
  /** Card P4.2: present ONLY when >=1 page item carries a `component_id`;
   * legacy pages keep the exact `{items, total}` envelope. */
  groups?: DriftComponentGroup[];
  /** Page-item ids in NO group, in items order (paired with `groups`). */
  ungrouped_event_ids?: string[];
}

/**
 * Fleet-wide counts for the CURRENT filter set (GET /events/summary, kanban T3).
 * Both count maps are 0-FILLED server-side over the closed vocabularies — every
 * rank/state key is ALWAYS present; never guard a missing key.
 */
export interface DriftSummary {
  total: number;
  severity_counts: Record<DriftSeverity, number>;
  status_counts: Record<DriftStatus, number>;
  /** Proposals sitting in drafted|gated within the same project/org scope. */
  awaiting_approval_count: number;
  /** Proposals that reached applied in the last 7 days (server clock). */
  fixes_applied_this_week: number;
}

/** One sandbox the fleet has SEEN — evented or merely probed (GET /workspaces, kanban T3). */
export interface DriftWorkspaceOption {
  workspace_id: string;
  event_count: number;
  /** NULL for a scan-only sandbox — a scan is NOT a detection; render "—", never a date. */
  last_detected_at: string | null;
}

export interface TriggerScanRequest {
  workspace_id?: string;
  project_id?: string;
  all?: boolean;
}

export interface TriggerScanResult {
  enqueued: number;
  queue: string;
}

export interface DriftScanRecord {
  id: string;
  workspace_id: string;
  project_id: string | null;
  layer: string;
  tool: string;
  /** `completed` | `failed` — the scan's own outcome vocabulary. */
  status: string;
  /** `in_sync` | `drift_detected` | `failed`; NULL while a scan is still running. */
  classification: string | null;
  exit_code: number | null;
  started_at: string;
  /** NULL for a running scan — render as "—", never as zero duration. */
  finished_at: string | null;
}

export interface DriftScanPage {
  items: DriftScanRecord[];
  /** Reflects the FILTERS, newest `started_at` first. */
  total: number;
}

export interface DriftScanFilters {
  workspace_id?: string;
  project_id?: string;
  /** Multi-select; serialized as a comma list (`completed`, `failed`). */
  status?: string[];
  limit?: number;
  offset?: number;
}

export interface ShadowInfraSnapshot {
  id: string;
  workspace_id: string;
  project_id: string | null;
  scan_started_at: string | null;
  scan_finished_at: string | null;
  /** COUNTERS ARE NULLABLE until the worker reports — never coerce to 0. */
  total_resources: number | null;
  matched_resources: number | null;
  shadow_resources: number | null;
  status: string;
  error_detail: string | null;
  created_at: string;
  updated_at: string;
}

/**
 * NOTE the envelope key: this endpoint answers `{ snapshots, total }` — NOT
 * `{ items, total }` like every other page in this file. Consumers must read
 * `.snapshots`; reaching for `.items` here yields undefined silently.
 */
export interface ShadowInfraHistoryPage {
  snapshots: ShadowInfraSnapshot[];
  total: number;
}

export interface TriggerShadowScanRequest {
  /** REQUIRED sandbox name (SAFE_NAME_RE grammar). */
  workspace_id: string;
  project_id?: string;
  regions?: string[];
  resource_types?: string[];
}

export interface TriggerShadowScanResult {
  queued: boolean;
  /** Minted server-side; the history row appears when the worker reports. */
  snapshot_id: string;
  queue: string;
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
    detail =
      body?.detail?.message ||
      body?.message ||
      (typeof body?.detail === 'string' ? body.detail : '');
  } catch {
    detail = '';
  }
  throw new Error(detail || `Failed to ${verb}: ${response.statusText}`);
};

/** Drop empties so an unfilled filter never becomes `?workspace_id=`. */
const prune = (params: Record<string, string | undefined>): string => {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && String(value).trim() !== '') {
      search.set(key, String(value));
    }
  });
  const query = search.toString();
  return query ? `?${query}` : '';
};

const getJson = async <T>(url: string, verb: string): Promise<T> => {
  const response = await fetch(url, { headers: getAuthHeaders() });
  if (!response.ok) await failure(response, verb);
  return (await response.json()) as T;
};

const postJson = async <T>(url: string, body: unknown, verb: string): Promise<T> => {
  const response = await fetch(url, {
    method: 'POST',
    headers: jsonHeaders(),
    body: JSON.stringify(body ?? {}),
  });
  if (!response.ok) await failure(response, verb);
  return (await response.json()) as T;
};

const patchJson = async <T>(url: string, body: unknown, verb: string): Promise<T> => {
  const response = await fetch(url, {
    method: 'PATCH',
    headers: jsonHeaders(),
    body: JSON.stringify(body ?? {}),
  });
  if (!response.ok) await failure(response, verb);
  return (await response.json()) as T;
};

/**
 * Commission a guarded remediation draft FOR a drift event (F2.8 -> F7.3 bridge).
 *
 * Lives HERE rather than in `services/remediationService.ts` on purpose: this card
 * owns the Drift Inbox CTA, and the F7 client is another stream's file. The verb
 * posts to the LIVE endpoint (`POST /api/remediation/proposals`, 201) whose request
 * model already anticipates exactly this call - `drift_event_id` ties the proposal
 * back to the observation that motivated it, and `trigger` labels the cause.
 *
 * Owner/admin gated server-side; a 403 arrives as a thrown Error like any refusal.
 * The 201's `{"item": …}` envelope is returned — the caller needs the draft's
 * id/status to close the handoff loop.
 */
export async function proposeRemediationForDrift(input: {
  project_id: string;
  drift_event_id: string;
  trigger?: string;
  notes?: string;
}): Promise<RemediationProposal> {
  const response = await fetch(`${API_BASE}/api/remediation/proposals`, {
    method: 'POST',
    headers: jsonHeaders(),
    body: JSON.stringify(input),
  });
  if (!response.ok) await failure(response, 'draft a remediation proposal');
  const payload = (await response.json()) as { item: RemediationProposal };
  return payload.item;
}

export const driftService = {
  /**
   * The inbox: server-filtered, newest detection first.
   *
   * Two call shapes are supported: the historical `listEvents(filters)` and
   * the Drift Inbox card's `listEvents(projectId, filters)` (kanban
   * t_bfafae89). A string first argument is treated as the project scope.
   *
   * Card P4.2: the response MAY additionally carry `groups` +
   * `ungrouped_event_ids` (component-grouped lanes) when at least one page
   * item is correlated; the client never strips unknown keys, so both shapes
   * pass through `DriftEventPage` untouched.
   */
  async listEvents(
    projectIdOrFilters: string | DriftEventFilters = {},
    filters: DriftEventFilters = {},
  ): Promise<DriftEventPage> {
    const merged: DriftEventFilters =
      typeof projectIdOrFilters === 'string'
        ? { ...filters, project_id: projectIdOrFilters }
        : projectIdOrFilters;
    const query = prune({
      workspace_id: merged.workspace_id,
      project_id: merged.project_id,
      source: merged.source,
      severity: (merged.severity ?? []).join(','),
      status: (merged.status ?? []).join(','),
      resource_address: merged.resource_address,
      since: merged.since,
      until: merged.until,
      limit: merged.limit === undefined ? undefined : String(merged.limit),
      offset: merged.offset === undefined ? undefined : String(merged.offset),
    });
    return getJson<DriftEventPage>(`${API_BASE}/api/drift/events${query}`, 'load drift events');
  },

  /** One event in full (carries `effective_status`). */
  async getEvent(id: string): Promise<DriftEvent> {
    return getJson<DriftEvent>(
      `${API_BASE}/api/drift/events/${encodeURIComponent(id)}`,
      'load the drift event',
    );
  },

  /** Just the deltas — what a remediation drafter actually consumes. */
  async getEventDiff(id: string): Promise<DriftEventDiff> {
    return getJson<DriftEventDiff>(
      `${API_BASE}/api/drift/events/${encodeURIComponent(id)}/diff`,
      'load the drift diff',
    );
  },

  /** "Seen, working on it." */
  async ackEvent(id: string): Promise<DriftEvent> {
    return postJson<DriftEvent>(
      `${API_BASE}/api/drift/events/${encodeURIComponent(id)}/ack`,
      {},
      'acknowledge the drift event',
    );
  },

  /** "Not for N hours." Server rejects anything outside 0.25–720. */
  async snoozeEvent(id: string, hours: number): Promise<DriftEvent> {
    return postJson<DriftEvent>(
      `${API_BASE}/api/drift/events/${encodeURIComponent(id)}/snooze`,
      { hours },
      'snooze the drift event',
    );
  },

  /** "Handled." — with an optional explanation for the auditor. */
  async resolveEvent(id: string, note?: string): Promise<DriftEvent> {
    return postJson<DriftEvent>(
      `${API_BASE}/api/drift/events/${encodeURIComponent(id)}/resolve`,
      { note: note ?? null },
      'resolve the drift event',
    );
  },

  /**
   * "Intentional — accepted into code." A CLOSURE like resolve (reuses the
   * resolved_* columns for who/when/why); every other triage verb then 409s.
   */
  async acceptEvent(id: string, note?: string): Promise<DriftEvent> {
    return postJson<DriftEvent>(
      `${API_BASE}/api/drift/events/${encodeURIComponent(id)}/accept`,
      { note: note ?? null },
      'accept the drift event',
    );
  },

  /** Ask the fleet to go and look. 202: "somebody WILL look". */
  async triggerScan(payload: TriggerScanRequest): Promise<TriggerScanResult> {
    return postJson<TriggerScanResult>(
      `${API_BASE}/api/drift/scans`,
      payload,
      'queue the drift scan',
    );
  },
  /**
   * Scan HISTORY (B-3): the ledger of past probes, newest `started_at` first.
   * A running scan carries NULL `finished_at`/`classification` — pass them
   * through so the UI can render "\u2014" instead of inventing a finish time.
   *
   * Accepts either `listScans(filters)` or `listScans(projectId, filters)`
   * (kanban t_bfafae89); a string first argument scopes to that project.
   */
  async listScans(
    projectIdOrFilters: string | DriftScanFilters = {},
    filters: DriftScanFilters = {},
  ): Promise<DriftScanPage> {
    const merged: DriftScanFilters =
      typeof projectIdOrFilters === 'string'
        ? { ...filters, project_id: projectIdOrFilters }
        : projectIdOrFilters;
    const query = prune({
      workspace_id: merged.workspace_id,
      project_id: merged.project_id,
      status: (merged.status ?? []).join(','),
      // limit/offset verbatim — CLAMPING IS LEFT TO THE SERVER (<=200 bounds).
      limit: merged.limit === undefined ? undefined : String(merged.limit),
      offset: merged.offset === undefined ? undefined : String(merged.offset),
    });
    return getJson<DriftScanPage>(`${API_BASE}/api/drift/scans${query}`, 'load drift scans');
  },

  /**
   * Queue a shadow-infrastructure probe (layer B). 202: the snapshot row is
   * minted NOW but its counters fill in only when the worker reports.
   * Ability-gated server-side (`drift:scan`); a 403 arrives as a thrown Error.
   */
  async triggerShadowScan(
    payload: TriggerShadowScanRequest,
  ): Promise<TriggerShadowScanResult> {
    return postJson<TriggerShadowScanResult>(
      `${API_BASE}/api/drift/shadow-infra/scan`,
      payload,
      'queue the shadow-infrastructure scan',
    );
  },

  /**
   * Shadow-scan history. RETURNS THE `snapshots` ENVELOPE UNTOUCHED — this is
   * the one page in the lane whose list key is `snapshots`, not `items`; do
   * not destructure it as if it were a `DriftEventPage`.
   */
  async listShadowHistory(filters: {
    workspace_id?: string;
    limit?: number;
    offset?: number;
  } = {}): Promise<ShadowInfraHistoryPage> {
    const query = prune({
      workspace_id: filters.workspace_id,
      limit: filters.limit === undefined ? undefined : String(filters.limit),
      offset: filters.offset === undefined ? undefined : String(filters.offset),
    });
    return getJson<ShadowInfraHistoryPage>(
      `${API_BASE}/api/drift/shadow-infra/history${query}`,
      'load the shadow-infra history',
    );
  },

  /**
   * Fleet counts for the SAME filters the inbox pages through (kanban T3).
   * SERVER-computed over ALL filtered rows — never derived from the loaded page.
   * Filter grammar is identical to listEvents minus paging (there is no page).
   */
  async getSummary(
    filters: Omit<DriftEventFilters, 'limit' | 'offset'> = {},
  ): Promise<DriftSummary> {
    const query = prune({
      workspace_id: filters.workspace_id,
      project_id: filters.project_id,
      source: filters.source,
      severity: (filters.severity ?? []).join(','),
      status: (filters.status ?? []).join(','),
      resource_address: filters.resource_address,
      since: filters.since,
      until: filters.until,
    });
    return getJson<DriftSummary>(
      `${API_BASE}/api/drift/events/summary${query}`,
      'load the drift summary',
    );
  },

  /**
   * Sandboxes the fleet has seen (evented OR merely scanned) — the workspace
   * picker's source of truth (kanban T3). SPELLING: the drift lane scopes by
   * `project_id` (unlike the proposals router's `project`). Limit/clamping
   * stays SERVER-side (default 50, max 200) — house doctrine.
   */
  async listWorkspaces(
    projectId?: string,
  ): Promise<{ items: DriftWorkspaceOption[]; total: number }> {
    const query = prune({ project_id: projectId });
    return getJson<{ items: DriftWorkspaceOption[]; total: number }>(
      `${API_BASE}/api/drift/workspaces${query}`,
      'load the drift workspaces',
    );
  },

  /**
   * Triage an event (sibling card t_c9124b1c contract): PATCH
   * `/api/drift/events/<id>` with `{status: 'waived' | 'dismissed'}` plus an
   * optional waiver expiry and justification. The live router today answers
   * triage via POST sub-resources; this method codes against the contract the
   * Drift Inbox ships with, and a runtime refusal surfaces as a thrown Error
   * (toast) rather than being silently swallowed.
   */
  async acknowledgeEvent(eventId: string, update: DriftEventUpdate): Promise<DriftEvent> {
    return patchJson<DriftEvent>(
      `${API_BASE}/api/drift/events/${encodeURIComponent(eventId)}`,
      update,
      'update the drift event',
    );
  },

  /**
   * Re-converge a drifted host (sibling card t_c9124b1c contract): POST
   * `/api/cm/<project_id>/remediate` with `{event_id, limit_host?}` and get
   * back `{run_id, accepted}`. `accepted: false` means the run was queued but
   * NOT accepted for execution — render that honestly, never as success.
   */
  async remediate(projectId: string, body: { event_id: string; limit_host?: string }): Promise<DriftRemediateResult> {
    return postJson<DriftRemediateResult>(
      `${API_BASE}/api/cm/${encodeURIComponent(projectId)}/remediate`,
      body,
      'remediate the drift event',
    );
  },
};

export default driftService;
