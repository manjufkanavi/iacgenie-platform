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
 *   POST /api/drift/scans { workspace_id|all }    -> 202 { enqueued, queue }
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

export type DriftSeverity = 'low' | 'medium' | 'high' | 'critical';

export type DriftSource = 'tofu' | 'chef' | 'puppet' | 'ansible' | 'cm';

export type DriftStatus = 'open' | 'acknowledged' | 'snoozed' | 'resolved';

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
 */
export async function proposeRemediationForDrift(input: {
  project_id: string;
  drift_event_id: string;
  trigger?: string;
  notes?: string;
}): Promise<void> {
  const response = await fetch(`${API_BASE}/api/remediation/proposals`, {
    method: 'POST',
    headers: jsonHeaders(),
    body: JSON.stringify(input),
  });
  if (!response.ok) await failure(response, 'draft a remediation proposal');
}

export const driftService = {
  /** The inbox: server-filtered, newest detection first. */
  async listEvents(filters: DriftEventFilters = {}): Promise<DriftEventPage> {
    const query = prune({
      workspace_id: filters.workspace_id,
      project_id: filters.project_id,
      source: filters.source,
      severity: (filters.severity ?? []).join(','),
      status: (filters.status ?? []).join(','),
      resource_address: filters.resource_address,
      since: filters.since,
      until: filters.until,
      limit: filters.limit === undefined ? undefined : String(filters.limit),
      offset: filters.offset === undefined ? undefined : String(filters.offset),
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

  /** Ask the fleet to go and look. 202: "somebody WILL look". */
  async triggerScan(payload: TriggerScanRequest): Promise<TriggerScanResult> {
    return postJson<TriggerScanResult>(
      `${API_BASE}/api/drift/scans`,
      payload,
      'queue the drift scan',
    );
  },
};

export default driftService;
