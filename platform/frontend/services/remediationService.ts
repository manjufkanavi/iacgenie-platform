// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for the guarded-remediation-loop endpoints (EVOLUTION-PLAN §F7,
 * "Backend/API" + "DB").
 *
 * STATUS OF THE CONTRACT: the FastAPI routers are LIVE — `routers/remediation.py`
 * (list/get/create/rollback) and `routers/approvals.py` (approve/reject/
 * apply-retry). The envelopes below mirror what the shipped backend answers.
 *
 * FETCH IDIOM: identical to services/humanReviewApi.ts — API_BASE from ../apiBase,
 * bearer token lifted from localStorage, and a thrown Error carrying the server's
 * `detail.message` (falling back to a plain sentence when the body is unusable).
 *
 * HONESTY RULE: this client FAILS LOUDLY. On a non-2xx response it throws with
 * the server's `detail.message` when present and a plain fallback otherwise —
 * there is no demo payload, no cached stand-in and no empty-array masquerading
 * as "the backend returned nothing". A 404 from a missing resource
 * surfaces as an error the caller must render as an error.
 */
import { API_BASE } from '../apiBase';

import type { RepairFileDiff } from '../pipeline/repairDiffUtils';
import type { DiffResource } from '../pipeline/DiffPanel';

export type ProposalStatus =
  | 'drafted'
  | 'gated'
  | 'rejected'
  | 'approved'
  | 'applied'
  | 'rolled_back'
  | 'expired';

export type GateId = 'g1' | 'g2' | 'g3' | 'g4' | 'critique';

export type GateVerdict = 'pass' | 'fail' | 'warn' | 'pending' | 'skipped';

export interface GateResult {
  gate: GateId;
  verdict: GateVerdict;
  reasons: string[];
  ran_at: string | null;
}

export interface BlastRadius {
  resources_added: number;
  resources_changed: number;
  resources_destroyed: number;
  environments: string[];
  estimated_cost_delta_usd: number | null;
  notes: string[];
}

export interface RollbackPlan {
  available: boolean;
  state_version: string | null;
  code_ref: string | null;
  plan_artifact: string | null;
  created_at: string | null;
  steps: string[];
}

/**
 * Positive allow-list rule (NOT a deny-list): applying is permitted only inside
 * one of these windows. `end <= start` means the window crosses midnight (e.g.
 * 22:00 → 02:00). Times are local "HH:MM"; `timezone` is carried for DISPLAY
 * only — comparisons happen against the caller's clock (see pipeline/changeWindow).
 */
export interface ChangeWindowRule {
  days: number[];
  start: string;
  end: string;
  timezone?: string;
}

export interface RemediationProposal {
  id: string;
  project_id: string;
  drift_event_id: string | null;
  status: ProposalStatus;
  title: string;
  /** Expected outcome / reasoning excerpt produced by the drafting agent. */
  summary: string;
  diff_files: RepairFileDiff[];
  /** May legitimately be [] when no resource-level classification ran. */
  impacted_resources: DiffResource[];
  gates: GateResult[];
  blast_radius: BlastRadius | null;
  rollback_plan: RollbackPlan | null;
  /** null / [] ⇒ unrestricted (any approver, any hour). */
  change_windows: ChangeWindowRule[] | null;
  /** Canonical role values (constants/roles) allowed to approve outside a window. */
  emergency_roles: string[];
  created_by_agent: string;
  created_at: string;
  approved_by: string | null;
  approved_at: string | null;
  window_ok: boolean | null;
  /**
   * P2c: set by the async drafting task when generation refused (e.g.
   * `suppression_violation` when the model tried to suppress findings instead of
   * fixing them). Optional + nullable — existing consumers are unaffected.
   */
  draft_error?: string | null;
}

const jsonHeaders = (): Record<string, string> => {
  const token = localStorage.getItem('iacgenie_token');
  return {
    'Content-Type': 'application/json',
    Authorization: `Bearer ${token}`,
  };
};

const unwrap = async (res: Response, fallbackMessage: string): Promise<any> => {
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail?.message || fallbackMessage);
  }
  return res.json();
};

/**
 * List proposals, optionally narrowed by lifecycle status and/or project.
 *
 * Tolerates BOTH plausible envelope shapes (bare array vs. `{items: [...]}`):
 * the pagination wrapper is a backend implementation detail that has not been
 * frozen yet, and guessing wrong must not blank the inbox. Anything that is not
 * an array degrades to `[]` — an EMPTY LIST IS STILL AN ANSWER, unlike a thrown
 * error, because it came back HTTP 200.
 */
export async function listProposals(
  status?: ProposalStatus,
  projectId?: string,
): Promise<RemediationProposal[]> {
  const params = new URLSearchParams();
  if (status) params.set('status', status);
  // SPELLING TRAP: the proposals router takes `project` (routers/remediation.py
  // list_proposals) — NOT the drift lane's `project_id`.
  if (projectId) params.set('project', projectId);
  const query = params.toString() ? `?${params.toString()}` : '';
  const res = await fetch(`${API_BASE}/api/remediation/proposals${query}`, {
    method: 'GET',
    headers: jsonHeaders(),
  });
  const payload = await unwrap(res, 'Failed to load remediation proposals');
  const rows = Array.isArray(payload) ? payload : payload?.items;
  return Array.isArray(rows) ? (rows as RemediationProposal[]) : [];
}

export async function getProposal(id: string): Promise<RemediationProposal> {
  const res = await fetch(`${API_BASE}/api/remediation/proposals/${encodeURIComponent(id)}`, {
    method: 'GET',
    headers: jsonHeaders(),
  });
  return (await unwrap(res, 'Failed to load remediation proposal')) as RemediationProposal;
}

/** Envelope of ``POST /proposals/{id}/approve`` (routers/approvals.py). */
export interface ApproveProposalResponse {
  item: RemediationProposal;
  /** Additive: false when the apply task could not be queued (fail-closed). */
  apply_queued?: boolean;
  decision: any;
}

/** Envelope of ``POST /proposals/{id}/reject`` (routers/approvals.py). */
export interface RejectProposalResponse {
  item: RemediationProposal;
  decision: any;
}

/** Envelope of ``POST /proposals/{id}/rollback`` (routers/remediation.py). */
export interface RollbackProposalResponse {
  item: RemediationProposal;
  rollback: any;
}

export async function approveProposal(id: string, comment?: string): Promise<ApproveProposalResponse> {
  const res = await fetch(`${API_BASE}/api/remediation/proposals/${id}/approve`, {
    method: 'POST',
    headers: jsonHeaders(),
    body: JSON.stringify({ comment }),
  });
  return (await unwrap(res, 'Failed to approve proposal')) as ApproveProposalResponse;
}

export async function rejectProposal(id: string, reason?: string): Promise<RejectProposalResponse> {
  const res = await fetch(`${API_BASE}/api/remediation/proposals/${id}/reject`, {
    method: 'POST',
    headers: jsonHeaders(),
    body: JSON.stringify({ reason }),
  });
  return (await unwrap(res, 'Failed to reject proposal')) as RejectProposalResponse;
}

export async function rollbackProposal(id: string): Promise<RollbackProposalResponse> {
  const res = await fetch(`${API_BASE}/api/remediation/proposals/${id}/rollback`, {
    method: 'POST',
    headers: jsonHeaders(),
    body: JSON.stringify({}),
  });
  return (await unwrap(res, 'Failed to roll back proposal')) as RollbackProposalResponse;
}

/** Envelope of ``POST /proposals/{id}/apply-retry`` (routers/approvals.py, kanban T2). */
export interface RetryApplyResponse {
  item: RemediationProposal;
  /** false when the broker refused the re-enqueue — fail-closed but DISCLOSED
   *  (mirrors approve); the row stays 'approved' and remains retryable. */
  apply_queued: boolean;
}

/** Re-queue the apply for an ALREADY-approved proposal (manager-gated, kanban T2). */
export async function retryApply(id: string): Promise<RetryApplyResponse> {
  const res = await fetch(`${API_BASE}/api/remediation/proposals/${id}/apply-retry`, {
    method: 'POST',
    headers: jsonHeaders(),
    body: JSON.stringify({}),
  });
  return (await unwrap(res, 'Failed to retry the proposal apply')) as RetryApplyResponse;
}

/** One audit_logs row surfaced by GET /proposals/{id}/timeline (kanban T14). */
export interface ProposalTimelineItem {
  id: string;
  action: string;
  actor_user_id: string | null;
  created_at: string | null;
  /** Decoded JSON details (object/string/null) — rendered by the timeline. */
  details: unknown;
}

/**
 * The audit trail of ONE proposal, oldest first (routers/approvals.py, T14).
 * Tolerates both envelope shapes like listProposals: an EMPTY LIST IS STILL
 * AN ANSWER (HTTP 200); a non-2xx still THROWS via unwrap().
 */
export async function getProposalTimeline(id: string): Promise<ProposalTimelineItem[]> {
  const res = await fetch(
    `${API_BASE}/api/remediation/proposals/${encodeURIComponent(id)}/timeline`,
    { method: 'GET', headers: jsonHeaders() },
  );
  const payload = await unwrap(res, 'Failed to load the proposal timeline');
  const rows = Array.isArray(payload) ? payload : payload?.items;
  return Array.isArray(rows) ? (rows as ProposalTimelineItem[]) : [];
}

// ---------------------------------------------------------------------------
// P2c — "Fix with AI" for security findings (ADDITIVE only)
// ---------------------------------------------------------------------------

/** One raw scanner finding as delivered by `POST /api/tofu/<sid>/security`. */
export interface SecurityFindingInput {
  scanner: string;
  check_id: string;
  severity: string;
  file?: string | null;
  line?: number | null;
  message: string;
}

/** A current buffer we KNOW (never a blank body for a file we never loaded). */
export interface SecurityFileInput {
  path: string;
  content: string;
}

/**
 * Commission an AI security-fix proposal: POST /api/remediation/proposals/security-fixes
 * (backend routers/remediation.py → 201 `{"item": <proposal row>}`). Generation is
 * ASYNC — the returned row starts `status:'drafted'` with title/summary/diff_files
 * NULL; poll getProposal() until diff_files arrive or draft_error is set.
 */
export async function createSecurityFixProposal(input: {
  project_id: string;
  source_session_id?: string | null;
  findings: SecurityFindingInput[];
  files: SecurityFileInput[];
}): Promise<RemediationProposal> {
  const res = await fetch(`${API_BASE}/api/remediation/proposals/security-fixes`, {
    method: 'POST',
    headers: jsonHeaders(),
    body: JSON.stringify({
      project_id: input.project_id,
      source_session_id: input.source_session_id ?? null,
      findings: input.findings,
      files: input.files,
    }),
  });
  const payload = await unwrap(res, 'Failed to commission a security fix proposal');
  // Envelope is `{"item": …}`; tolerate a bare object too (implementation detail).
  return ((payload?.item ?? payload) as RemediationProposal);
}
