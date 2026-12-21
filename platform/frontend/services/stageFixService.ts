// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for the T8 stage-fix loop endpoint (POST /api/tofu/{sid}/stage-fixes).
 *
 * HOUSE CONVENTION: one module per backend router family — this lives under
 * /api/tofu/* like useCmStages' transport, so it does NOT extend
 * services/remediationService.ts (that module owns /api/remediation/*).
 * FETCH IDIOM copied deliberately: API_BASE from ../apiBase, bearer token
 * lifted from localStorage('iacgenie_token') (remediationService jsonHeaders),
 * AbortSignal support (useCmStages) and a typed error class carrying status +
 * code (CmStageTransportError pattern) so the review card can branch on
 * STAGE_FIX_STALE_CONTEXT vs STAGE_FIX_ATTEMPT_CAP_EXCEEDED.
 *
 * HONESTY RULE: non-2xx throws {@link StageFixError} with the server's own
 * wording — never a fabricated proposal, never an empty-list stand-in.
 */
import { API_BASE } from '../apiBase';

import type { ToolId } from '../constants/stagePipelines';

/** Lifecycle phase of one stage-fix loop, surfaced in the AI rail. */
export type StageFixPhase =
  | 'proposed'
  | 'verifying'
  | 'passed'
  | 'reopened'
  | 'capped'
  | 'stale'
  | 'rejected';

export interface StageFixHunk {
  file: string;
  /** Raw unified-diff hunk text (`@@ …` header + +/-/ctx lines). */
  hunk_text: string;
  base_sha: string;
}

/** Body of POST /api/tofu/{sid}/stage-fixes (200). */
export interface StageFixProposal {
  proposal_id: string;
  hunks: StageFixHunk[];
  attempt: number;
  max_attempts: number;
}

/** Rail chip summary (AiSidePanel). */
export interface StageFixProposalSummary {
  proposalId: string;
  tool: ToolId;
  stage: string;
  attempt: number;
  maxAttempts: number;
  phase: StageFixPhase;
}

/** Well-known 409 codes the server returns for bounded-loop decisions. */
export const STAGE_FIX_STALE_CONTEXT = 'STAGE_FIX_STALE_CONTEXT';
export const STAGE_FIX_ATTEMPT_CAP_EXCEEDED = 'STAGE_FIX_ATTEMPT_CAP_EXCEEDED';

/**
 * Translate the frontend {@link ToolId} vocabulary into the stage-fix router's
 * wire vocabulary. The backend dispatches on exactly two tool families —
 * `tofu` (OpenTofu provisioning) and `cm` (any configuration-management tool;
 * the elected CM tool is resolved server-side at draft time) — while the UI
 * tracks the concrete tool id. Sending the raw ToolId (e.g. "opentofu") makes
 * the router reject the request with 400 UNKNOWN_STAGE.
 */
function toWireTool(tool: ToolId): 'tofu' | 'cm' {
  return tool === 'opentofu' ? 'tofu' : 'cm';
}

/** Typed transport failure carrying HTTP status + machine-readable code. */
export class StageFixError extends Error {
  readonly status: number;
  readonly code: string | null;

  constructor(message: string, status: number, code: string | null = null) {
    super(message);
    this.name = 'StageFixError';
    this.status = status;
    this.code = code;
  }
}

export interface RequestStageFixOptions {
  sessionId: string;
  tool: ToolId;
  stage: string;
  errorLog: string;
  filePath: string;
  contentSha256: string;
  /** Client-side attempt counter for the active (tool, stage) loop (server re-enforces). */
  attempt: number;
  signal?: AbortSignal;
  /** Override the bearer token (defaults to localStorage 'iacgenie_token'). */
  authToken?: string | null;
}

const readToken = (explicit?: string | null): string | null => {
  if (explicit !== undefined) return explicit;
  try {
    return localStorage.getItem('iacgenie_token');
  } catch {
    return null;
  }
};

/** Tolerant error-code extraction: {detail:{code}} | {code} | {message}/{detail}. */
const parseErrorBody = (body: unknown): { message: string; code: string | null } => {
  if (typeof body !== 'object' || body === null) {
    return { message: '', code: null };
  }
  const record = body as Record<string, unknown>;
  const detail = record.detail;
  const detailObj = typeof detail === 'object' && detail !== null ? (detail as Record<string, unknown>) : null;
  const code =
    (typeof detailObj?.code === 'string' && detailObj.code) ||
    (typeof record.code === 'string' && record.code) ||
    null;
  const message =
    (typeof detailObj?.message === 'string' && detailObj.message) ||
    (typeof detail === 'string' && detail) ||
    (typeof record.message === 'string' && record.message) ||
    (typeof record.error === 'string' && record.error) ||
    '';
  return { message, code };
};

const asHunks = (value: unknown): StageFixHunk[] => {
  if (!Array.isArray(value)) return [];
  return value.map((entry) => {
    const row = (typeof entry === 'object' && entry !== null ? entry : {}) as Record<string, unknown>;
    return {
      file: typeof row.file === 'string' ? row.file : '',
      hunk_text: typeof row.hunk_text === 'string' ? row.hunk_text : '',
      base_sha: typeof row.base_sha === 'string' ? row.base_sha : '',
    };
  });
};

const asNumber = (value: unknown, fallback: number): number =>
  typeof value === 'number' && Number.isFinite(value) ? value : fallback;

/**
 * Commission ONE stage-fix proposal. Throws {@link StageFixError} on any
 * non-2xx; the caller branches on `code` for the 409 stale/cap decisions.
 */
export async function requestStageFix(opts: RequestStageFixOptions): Promise<StageFixProposal> {
  const token = readToken(opts.authToken);
  const url = `${API_BASE}/api/tofu/${encodeURIComponent(opts.sessionId)}/stage-fixes`;
  const res = await fetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify({
      tool: toWireTool(opts.tool),
      stage: opts.stage,
      error_log: opts.errorLog,
      file_path: opts.filePath,
      content_sha256: opts.contentSha256,
      attempt: opts.attempt,
    }),
    ...(opts.signal ? { signal: opts.signal } : {}),
  });

  if (!res.ok) {
    const body: unknown = await res.json().catch(() => ({}));
    const parsed = parseErrorBody(body);
    throw new StageFixError(
      parsed.message || `stage-fix request failed (HTTP ${res.status})`,
      res.status,
      parsed.code
    );
  }

  const body: unknown = await res.json();
  const record = (typeof body === 'object' && body !== null ? body : {}) as Record<string, unknown>;
  return {
    proposal_id:
      (typeof record.proposal_id === 'string' && record.proposal_id) ||
      (typeof record.id === 'string' && record.id) ||
      '',
    hunks: asHunks(record.hunks),
    attempt: asNumber(record.attempt, opts.attempt),
    max_attempts: asNumber(record.max_attempts, 3),
  };
}

/**
 * SHA-256 hex of a buffer's UTF-8 bytes — the content fingerprint the server
 * compares against its own copy (stale-context detection).
 */
export async function computeContentSha256(content: string): Promise<string> {
  const digest = await globalThis.crypto.subtle.digest('SHA-256', new TextEncoder().encode(content));
  return Array.from(new Uint8Array(digest))
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('');
}
