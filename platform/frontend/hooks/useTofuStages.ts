// SPDX-License-Identifier: MPL-2.0
/**
 * useTofuStages — real OpenTofu stage driving for the workspace panel (VFY-1.3).
 *
 * Replaces the previous simulated pipeline with calls to the live backend
 * contract delivered by VFY-0.4:
 *   POST /api/tofu/<session>/<stage>   (fmt | init | validate | plan | apply)
 *   GET  /api/tofu/<session>/status
 *
 * Design notes:
 *  - REST is the source of truth. Every user visible string shown in the stage
 *    bar or forwarded to the log console is derived from server response fields
 *    (exit_code, duration_ms, diagnostics, artifacts, tails). Nothing is invented.
 *  - The autonomous-mode WebSocket mirror is strictly supplementary: any error
 *    frame, close or socket fault disables it silently and REST keeps working.
 *  - Editor buffers are flushed to the sandbox as a *delta*: only files whose
 *    content fingerprint changed since the last acknowledged run are uploaded,
 *    and files the editor never loaded (blank content) are never sent, so a
 *    half-mounted workspace can never clobber server truth with empty files.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
export interface TofuStage {
  id: string;
  label: string;
  status: 'idle' | 'running' | 'success' | 'failed';
  errorLog?: string;
}
import { API_BASE } from '../apiBase';
import { localAuthService } from '../services/localAuthService';
import type { SecurityFinding } from '../ui/diagnosticsMarkers';

export type TofuUiStageId = 'format' | 'init' | 'validate' | 'security' | 'plan' | 'apply';

export interface StageGate {
  enabled: boolean;
  reason?: string;
}

export interface TofuStageLogEntry {
  stage: string; // e.g. 'tofu_fmt', 'tofu_validate', 'tofu_pipeline', 'tofu_ws'
  status: 'success' | 'error' | 'running' | 'info';
  message: string;
}

export interface UseTofuStagesOptions {
  sessionId?: string | null;
  /** Snapshot of editor buffers whose content is KNOWN. The hook defensively drops
   *  entries with empty-string content (never clobber server files with blanks). */
  getFiles: () => Array<{ path: string; content: string }>;
  onLog?: (entry: TofuStageLogEntry) => void;
  /** Mirror autonomous-mode WS events. Default true. */
  wsMirror?: boolean;
  /**
   * VFY-2.3: real plan-approval state folded into the Apply gate. Supply the
   * value read from `GET /api/tofu/<sid>/plan`; omit/null to keep the legacy
   * "plan success ≈ approved" approximation (existing tests rely on that).
   */
  planApproval?: PlanApprovalState | null;
}

export interface RepairProgress {
  stage: TofuUiStageId;
  attempt: number;
  maxAttempts: number;
}

export interface LatestStageFailure {
  stage: TofuUiStageId;
  result: TofuStageResult;
}

export interface UseTofuStagesReturn {
  stages: TofuStage[];
  isExecuting: boolean;
  ready: boolean;
  wsMirrored: boolean;
  eligibility: Record<TofuUiStageId, StageGate>;
  runStage: (stage: TofuUiStageId) => Promise<boolean>;
  runAll: () => Promise<boolean>;
  cancel: () => void;
  refresh: () => Promise<void>;
  /** VFY-1.4: last server/WS stage result observed per stage (immutable writes). */
  lastResults: Partial<Record<TofuUiStageId, TofuStageResult>>;
  /** VFY-1.4: diagnostics belonging to the most recent failing observation. */
  diagnostics: StageDiagnostic[];
  /** VFY-1.4: which stage the LLM self-repair loop is currently chewing on. */
  repair: RepairProgress | null;
  /** P2b: last parsed security outcome for the session (null until observed/cleared). */
  securityOutcome: SecurityOutcomeState | null;
}

/** P2b: parsed `POST /api/tofu/<sid>/security` response state. */
export interface SecurityOutcomeState {
  verdict: 'pass' | 'fail' | 'skip';
  findings: SecurityFinding[];
  warning?: string | null; // server 'warning' string (skip case) or null
}

export const STAGE_ORDER: TofuUiStageId[] = ['format', 'init', 'validate', 'security', 'plan', 'apply'];
export const LABELS: Record<TofuUiStageId, string> = {
  format: 'Format',
  init: 'Init',
  validate: 'Validate',
  security: 'Security',
  plan: 'Plan',
  apply: 'Apply',
};
export const BACKEND_STAGE: Record<TofuUiStageId, string> = {
  format: 'fmt',
  init: 'init',
  validate: 'validate',
  security: 'security',
  plan: 'plan',
  apply: 'apply',
};
const MAX_FILES = 500;
const MAX_TOTAL_BYTES = 5 * 1024 * 1024;

/** Backend stage name -> UI stage id (inverse of BACKEND_STAGE). */
export const FRONTEND_STAGE: Record<string, TofuUiStageId | undefined> = {
  fmt: 'format',
  init: 'init',
  validate: 'validate',
  security: 'security',
  plan: 'plan',
  apply: 'apply',
};

/** Prerequisite chain used by the eligibility gate. */
const PREREQUISITE: Record<TofuUiStageId, TofuUiStageId | null> = {
  format: null,
  init: 'format',
  validate: 'init',
  security: 'validate',
  plan: 'security',
  apply: 'plan',
};

const MAX_DIAGNOSTICS_RENDERED = 10;
const FALLBACK_TAIL_CHARS = 800;
const MAX_ATTEMPTS = 10;
/** Stable identity for "nothing diagnosed" so memoised consumers stay quiescent. */
const NO_DIAGNOSTICS: StageDiagnostic[] = [];

/** Plan §5: bounded self-repair attempts per stage. Mirrors the backend budget. */
export const REPAIR_MAX_ATTEMPTS_PER_STAGE = 3;

export interface StageDiagnostic {
  severity?: string;
  message?: string;
  file?: string | null;
  line?: number | null;
  column?: number | null;
  snippet?: string | null;
}

export interface StageArtifacts {
  tfplan?: string;
  planned_add?: number;
  planned_change?: number;
  planned_destroy?: number;
  added?: number;
  changed?: number;
  destroyed?: number;
  summary?: string;
}

/** §4.1 StageResult plus the two additive keys (session_id, files_saved). */
export interface TofuStageResult {
  stage?: string;
  attempt?: number;
  exit_code?: number | null;
  ok?: boolean;
  stdout_tail?: string;
  stderr_tail?: string;
  duration_ms?: number;
  diagnostics?: StageDiagnostic[];
  artifacts?: StageArtifacts;
  log_ref?: string;
  session_id?: string;
  files_saved?: number;
  /**
   * VFY-3.4 (C1): the simulated-apply footprint the server attaches to a successful
   * `apply` stage response. Purely additive typing — nothing here drives behaviour,
   * consumers (`ui/SimulatedApplySection`) simply read whatever arrived.
   *
   * `lifecycle` carries the `<sim-status state>` shape (verify checklist,
   * destroy_due_at, retention_hours, …) so the panel can paint ground truth from
   * Floci without a second round trip.
   */
  sim?: {
    profile?: string;
    sim_target?: string;
    endpoint?: string;
    skipped?: number;
    kept?: number;
    lifecycle?: Record<string, unknown> | null;
  } | null;
}

interface DeltaFile {
  path: string;
  content: string;
}

interface WsEnvelope {
  type?: string;
  session_id?: string;
  data?: Record<string, unknown>;
  timestamp?: string;
  error?: string;
  message?: string;
}

// ---------------------------------------------------------------------------
// Pure helpers
// ---------------------------------------------------------------------------

const toFiniteNumber = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

const exitLabel = (value: unknown): string => {
  const n = toFiniteNumber(value);
  return n === null ? 'n/a' : String(n);
};

const durationLabel = (value: unknown): string => {
  const n = toFiniteNumber(value);
  return n === null ? 'unknown' : String(n);
};

const asString = (value: unknown): string => (typeof value === 'string' ? value : '');

/** Tiny FNV-1a 32-bit — cheap change detection for the delta upload. */
const fnv1a32 = (input: string): number => {
  let hash = 0x811c9dc5;
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return hash >>> 0;
};

const fingerprint = (content: string): string => `${content.length}:${fnv1a32(content)}`;

const isAbortError = (err: unknown): boolean =>
  typeof err === 'object' && err !== null && (err as { name?: unknown }).name === 'AbortError';

const uiStageFromBackend = (backendStage: string): TofuUiStageId | null =>
  FRONTEND_STAGE[backendStage] ?? null;

/**
 * VFY-2.3: real plan-approval state, sourced from `GET /api/tofu/<sid>/plan`.
 *
 * `hasPlan`  — a reviewable plan is recorded for the session.
 * `approved` — the recorded approval binds to the plan's current semantic sha256.
 */
export interface PlanApprovalState {
  hasPlan: boolean;
  approved: boolean;
}

/**
 * Gate computation.
 *
 * VFY-2.3: when `planApproval` is supplied, the Apply stage additionally requires
 * a recorded, sha256-bound approval (the server gate that backs the HTTP 409 on
 * `POST /apply`). When it is omitted/null the historic approximation stands — a
 * successful `tofu plan` is treated as sufficient — so existing callers and tests
 * keep their behaviour. The workspace panel always supplies the real state.
 */
export function computeEligibility(
  results: Partial<Record<TofuUiStageId, 'success' | 'failed'>>,
  running: ReadonlySet<TofuUiStageId>,
  hasSession: boolean,
  hasToken: boolean,
  planApproval?: PlanApprovalState | null
): Record<TofuUiStageId, StageGate> {
  const gates = {} as Record<TofuUiStageId, StageGate>;
  for (const stage of STAGE_ORDER) {
    if (!hasSession) {
      gates[stage] = { enabled: false, reason: 'No workspace session connected' };
      continue;
    }
    if (!hasToken) {
      gates[stage] = { enabled: false, reason: 'Sign in required' };
      continue;
    }
    if (running.has(stage)) {
      gates[stage] = { enabled: false, reason: 'Currently running' };
      continue;
    }
    const prerequisite = PREREQUISITE[stage];
    if (prerequisite && results[prerequisite] !== 'success') {
      gates[stage] = { enabled: false, reason: `Requires ${LABELS[prerequisite]} to succeed first` };
      continue;
    }
    // VFY-2.3 human gate: Apply stays locked until the plan is approved.
    if (stage === 'apply' && planApproval) {
      if (!planApproval.hasPlan) {
        gates[stage] = { enabled: false, reason: 'Run Plan to produce a reviewable plan' };
        continue;
      }
      if (!planApproval.approved) {
        gates[stage] = { enabled: false, reason: 'Approve the plan before applying' };
        continue;
      }
    }
    gates[stage] = { enabled: true };
  }
  return gates;
}

/** Success prose built exclusively from server-reported fields. */
export function describeSuccess(backendStage: string, body: TofuStageResult): string {
  const timing = `(exit ${exitLabel(body.exit_code)}, ${durationLabel(body.duration_ms)} ms)`;
  const artifacts: StageArtifacts = body.artifacts && typeof body.artifacts === 'object' ? body.artifacts : {};

  switch (backendStage) {
    case 'fmt': {
      const printed = asString(body.stdout_tail).trim();
      return printed
        ? `tofu fmt finished ${timing}\nFormatted: ${printed}`
        : `tofu fmt finished ${timing}`;
    }
    case 'validate':
      return `tofu validate: configuration valid ${timing}`;
    case 'plan': {
      const add = toFiniteNumber(artifacts.planned_add);
      const change = toFiniteNumber(artifacts.planned_change);
      const destroy = toFiniteNumber(artifacts.planned_destroy);
      if (add !== null && change !== null && destroy !== null) {
        return `tofu plan: ${add} to add, ${change} to change, ${destroy} to destroy (${durationLabel(
          body.duration_ms
        )} ms)`;
      }
      return `tofu plan finished ${timing}; resource summary unavailable`;
    }
    case 'apply': {
      const summary = asString(artifacts.summary).trim();
      if (summary) return `tofu apply: ${summary}`;
      const added = toFiniteNumber(artifacts.added);
      const changed = toFiniteNumber(artifacts.changed);
      const destroyed = toFiniteNumber(artifacts.destroyed);
      if (added !== null && changed !== null && destroyed !== null) {
        return `tofu apply: ${added} added, ${changed} changed, ${destroyed} destroyed (${durationLabel(
          body.duration_ms
        )} ms)`;
      }
      return `tofu apply finished ${timing}`;
    }
    default:
      return `tofu ${backendStage} finished ${timing}`;
  }
}

/** Failure rendering for a StageResult-shaped body (diagnostics first). */
export function renderFailure(body: TofuStageResult, backendStage?: string): string {
  const stage = backendStage || asString(body.stage) || 'stage';
  const lines: string[] = [
    `tofu ${stage} failed (exit ${exitLabel(body.exit_code)}, ${durationLabel(body.duration_ms)} ms)`,
  ];

  const diagnostics = Array.isArray(body.diagnostics) ? body.diagnostics.slice(0, MAX_DIAGNOSTICS_RENDERED) : [];
  for (const diag of diagnostics) {
    if (!diag || typeof diag !== 'object') continue;
    const severity = asString(diag.severity).trim() || 'diagnostic';
    const message = asString(diag.message).trim() || '(no message reported)';
    const locatorParts = [diag.file, diag.line, diag.column]
      .filter((part) => part !== null && part !== undefined && part !== '')
      .map((part) => String(part));
    const locator = locatorParts.join(':');
    lines.push(locator ? `[${severity}] ${message} (${locator})` : `[${severity}] ${message}`);
    const snippet = asString(diag.snippet).trim();
    if (snippet) lines.push(`    ↳ ${asString(diag.snippet)}`);
  }

  if (diagnostics.length === 0) {
    const stderr = asString(body.stderr_tail);
    const stdout = asString(body.stdout_tail);
    const tail = stderr.trim() ? stderr : stdout;
    lines.push(tail.trim() ? `stderr:${tail.slice(-FALLBACK_TAIL_CHARS)}` : 'no output captured');
  }

  return lines.join('\n');
}

// ---------------------------------------------------------------------------
// P2b — Security outcome helpers (pure, unit-testable)
// ---------------------------------------------------------------------------

const MAX_SECURITY_FINDINGS_RENDERED = 10;

/** Lowercase verdict whitelist; anything else is unreadable (fail-closed). */
export function parseSecurityVerdict(raw: unknown): 'pass' | 'fail' | 'skip' | null {
  const normalized = typeof raw === 'string' ? raw.trim().toLowerCase() : '';
  return normalized === 'pass' || normalized === 'fail' || normalized === 'skip'
    ? (normalized as 'pass' | 'fail' | 'skip')
    : null;
}

const securityFindingCount = (body: unknown): number => {
  const obj = body && typeof body === 'object' ? (body as Record<string, unknown>) : {};
  return Array.isArray(obj.findings) ? obj.findings.length : 0;
};

const securityWarningText = (body: unknown): string => {
  const obj = body && typeof body === 'object' ? (body as Record<string, unknown>) : {};
  return typeof obj.warning === 'string' ? obj.warning.trim() : '';
};

/**
 * Failure prose for a security outcome dict — built from server fields ONLY
 * (no invented timings/exit codes; the outcome dict carries none):
 *   security scan failed — verdict fail
 *   [HIGH] checkov · CKV_AWS_20: message (file:line)   (≤10 findings)
 * Empty parts are omitted rather than padded.
 */
export function describeSecurityFailure(body: unknown): string {
  const obj = body && typeof body === 'object' ? (body as Record<string, unknown>) : {};
  const verdict = typeof obj.verdict === 'string' && obj.verdict.trim()
    ? obj.verdict.trim().toLowerCase()
    : 'unknown';
  const lines = [`security scan failed — verdict ${verdict}`];

  const findings = Array.isArray(obj.findings)
    ? obj.findings.slice(0, MAX_SECURITY_FINDINGS_RENDERED)
    : [];
  for (const entry of findings) {
    if (!entry || typeof entry !== 'object') continue;
    const finding = entry as Record<string, unknown>;
    const severity =
      typeof finding.severity === 'string' && finding.severity.trim()
        ? finding.severity.trim().toUpperCase()
        : '';
    const scanner = typeof finding.scanner === 'string' ? finding.scanner.trim() : '';
    const checkId = typeof finding.check_id === 'string' ? finding.check_id.trim() : '';
    const chip = [scanner, checkId].filter(Boolean).join(' · ');
    const message = typeof finding.message === 'string' ? finding.message.trim() : '';
    const file = typeof finding.file === 'string' ? finding.file.trim() : '';
    const line =
      typeof finding.line === 'number' && Number.isFinite(finding.line) ? String(finding.line) : '';
    const locator = [file, line].filter(Boolean).join(':');

    const head = [chip, message].filter(Boolean).join(': ');
    const rendered = [head, locator ? `(${locator})` : ''].filter(Boolean).join(' ');
    if (!rendered) continue;
    lines.push(severity ? `[${severity}] ${rendered}` : rendered);
  }

  return lines.join('\n');
}

/** Success/skip prose from verdict + findings count (+ the server warning on skip). */
export function describeSecuritySuccess(body: unknown): string {
  const verdict = parseSecurityVerdict(
    body && typeof body === 'object' ? (body as Record<string, unknown>).verdict : undefined
  );
  const label = verdict ?? 'unknown';
  const base = `security scan: verdict ${label} — ${securityFindingCount(body)} finding(s)`;
  if (label === 'skip') {
    const warning = securityWarningText(body);
    return warning ? `${base}\n${warning}` : base;
  }
  return base;
}

/** Transport-level (non-2xx) description. Never invents a reason. */
export async function describeTransportError(res: Response, backendStage: string): Promise<string> {
  let detail = '';
  try {
    const parsed = (await res.json()) as Record<string, unknown> | null;
    if (parsed && typeof parsed === 'object') {
      const raw = parsed.detail;
      if (typeof raw === 'string') {
        detail = raw;
      } else if (raw && typeof raw === 'object') {
        const shaped = raw as { message?: unknown; error?: unknown };
        if (typeof shaped.message === 'string') detail = shaped.message;
        else if (typeof shaped.error === 'string') detail = shaped.error;
      }
      if (!detail && typeof parsed.error === 'string') detail = parsed.error;
      if (!detail && typeof parsed.message === 'string') detail = parsed.message;
    }
  } catch (parseErr) {
    console.debug('[tofu] non-JSON error body:', parseErr);
  }

  if (!detail) detail = res.statusText || `HTTP ${res.status}`;
  if (res.status === 401) detail = `${detail} — sign in again`;
  if (res.status === 403 && detail === res.statusText) detail = 'Not authorized for this tofu session';

  let suffix = '';
  if (res.status === 429) {
    const retryAfter = typeof res.headers?.get === 'function' ? res.headers.get('Retry-After') : null;
    if (retryAfter) suffix = ` — retry after ${retryAfter}s`;
  }

  return `tofu ${backendStage} request failed (HTTP ${res.status}): ${detail}${suffix}`;
}

/**
 * GT-3 §4: lift the HTTP status + server reason back OUT of a message that already
 * carries the shared failure envelope. Both producers phrase failures identically:
 *   describeTransportError -> "tofu <stage> request failed (HTTP <status>): <detail>"
 *   TofuPlanError/ensureOk -> "<subject> failed (HTTP <status>): <reason>"
 * Panels use this to turn a failed stage's `errorLog` into a status-specific cue
 * (403 / 404 / 409) without re-implementing the grammar. Pure string work: no I/O,
 * no throwing. Messages without the envelope report `status: null` and quote the
 * whole message as the detail so nothing is ever swallowed.
 */
export function classifyTofuHttpFailure(
  message: string | null | undefined
): { status: number | null; detail: string } {
  const text = typeof message === 'string' ? message : '';
  if (!text.trim()) return { status: null, detail: '' };

  const envelope = /\(HTTP\s+(\d{3})\)/.exec(text);
  if (!envelope) return { status: null, detail: text.trim() };

  const status = Number.parseInt(envelope[1], 10);
  // Reason clause = everything after the FIRST colon that follows the envelope.
  const colonStart = text.indexOf(':', envelope.index + envelope[0].length);
  if (colonStart < 0) return { status, detail: text.trim() };
  return { status, detail: text.slice(colonStart + 1).trim() };
}

const readAuthToken = (): string | null => {
  try {
    const token = localAuthService.getAuthToken();
    if (token) return token;
  } catch (err) {
    console.debug('[tofu] auth service lookup failed:', err);
  }
  try {
    return localStorage.getItem('iacgenie_token');
  } catch (err) {
    console.debug('[tofu] localStorage unavailable:', err);
    return null;
  }
};

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

export function useTofuStages(options: UseTofuStagesOptions): UseTofuStagesReturn {
  const { sessionId = null, wsMirror = true } = options;

  const [stages, setStages] = useState<TofuStage[]>(() =>
    STAGE_ORDER.map((id) => ({ id, label: LABELS[id], status: 'idle' as const }))
  );
  const [isExecuting, setIsExecuting] = useState(false);
  const [wsMirrored, setWsMirrored] = useState(false);
  // Bumped whenever the observation ledger changes so the gate map recomputes.
  const [, setLedgerRevision] = useState(0);

  // VFY-1.4 additive observability. Each of these is a *mirror*: a ref holding the
  // synchronous truth (safe inside WS/REST callbacks) paired with state so React
  // consumers actually re-render when the picture changes.
  const [lastResults, setLastResults] = useState<Partial<Record<TofuUiStageId, TofuStageResult>>>({});
  const lastResultsRef = useRef<Partial<Record<TofuUiStageId, TofuStageResult>>>({});
  const [latestFailure, setLatestFailure] = useState<LatestStageFailure | null>(null);
  const latestFailureRef = useRef<LatestStageFailure | null>(null);
  const [repair, setRepair] = useState<RepairProgress | null>(null);
  // P2b: parsed security outcome (state for consumers, ref for sync access).
  const [securityOutcome, setSecurityOutcomeState] = useState<SecurityOutcomeState | null>(null);
  const securityOutcomeRef = useRef<SecurityOutcomeState | null>(null);

  const mountedRef = useRef(true);
  const resultsRef = useRef<Partial<Record<TofuUiStageId, 'success' | 'failed'>>>({});
  const localRunningRef = useRef<Set<TofuUiStageId>>(new Set());
  const sentFingerprintsRef = useRef<Map<string, string>>(new Map());
  const attemptRef = useRef<Partial<Record<TofuUiStageId, number>>>({});
  const controllersRef = useRef<Map<TofuUiStageId, AbortController>>(new Map());
  const cancelRequestedRef = useRef(false);
  const execDepthRef = useRef(0);
  const wsRef = useRef<WebSocket | null>(null);

  // Read-only mirror of the latest options so the imperative callbacks below can
  // stay referentially stable without ever acting on a stale snapshot.
  const optionsRef = useRef(options);
  optionsRef.current = options;

  const token = readAuthToken();
  const hasSession = Boolean(sessionId);
  const hasToken = Boolean(token);
  const ready = hasSession && hasToken;

  const emitLog = useCallback((entry: TofuStageLogEntry) => {
    const sink = optionsRef.current.onLog;
    if (!sink) return;
    try {
      sink(entry);
    } catch (err) {
      console.debug('[tofu] log sink threw:', err);
    }
  }, []);

  const bumpLedger = useCallback(() => {
    if (!mountedRef.current) return;
    setLedgerRevision((revision) => revision + 1);
  }, []);

  /** Write-through setter for the security outcome (ref first, state after). */
  const setSecurityOutcome = useCallback((next: SecurityOutcomeState | null) => {
    securityOutcomeRef.current = next;
    if (!mountedRef.current) return;
    setSecurityOutcomeState(next);
  }, []);

  /** Remember the newest stage result. Immutable spread so consumers can memo on it. */
  const rememberResult = useCallback((stage: TofuUiStageId, result: TofuStageResult) => {
    lastResultsRef.current = { ...lastResultsRef.current, [stage]: result };
    if (!mountedRef.current) return;
    setLastResults(lastResultsRef.current);
  }, []);

  /** Remember (or forget) the failing observation the diagnostics view reflects. */
  const rememberFailure = useCallback((failure: LatestStageFailure | null) => {
    latestFailureRef.current = failure;
    if (!mountedRef.current) return;
    setLatestFailure(failure);
  }, []);

  /** Self-repair progress belongs to exactly one stage; finishing clears it. */
  const clearRepairFor = useCallback((stage: TofuUiStageId) => {
    setRepair((previous) => (previous && previous.stage === stage ? null : previous));
  }, []);

  const patchStage = useCallback(
    (stage: TofuUiStageId, status: TofuStage['status'], errorLog?: string) => {
      if (!mountedRef.current) return;
      setStages((previous) =>
        previous.map((item) => (item.id === stage ? { ...item, status, errorLog } : item))
      );
    },
    []
  );

  /** Stale successes below the observed stage are no longer trustworthy. */
  const invalidateDownstream = useCallback((stage: TofuUiStageId) => {
    const index = STAGE_ORDER.indexOf(stage);
    if (index < 0) return;
    const downstream = STAGE_ORDER.slice(index + 1);
    for (const later of downstream) {
      delete resultsRef.current[later];
    }
    // P2b: stale security findings must not linger in the pane once an earlier
    // stage re-run invalidates the security stage.
    if (downstream.includes('security')) {
      setSecurityOutcome(null);
    }
    if (downstream.length === 0 || !mountedRef.current) return;
    setStages((previous) =>
      previous.map((item) =>
        downstream.includes(item.id as TofuUiStageId) ? { ...item, status: 'idle', errorLog: undefined } : item
      )
    );
  }, [setSecurityOutcome]);

  const recordOutcome = useCallback(
    (stage: TofuUiStageId, outcome: 'success' | 'failed') => {
      resultsRef.current[stage] = outcome;
      invalidateDownstream(stage);
      bumpLedger();
    },
    [bumpLedger, invalidateDownstream]
  );

  const beginLocalRun = useCallback((stage: TofuUiStageId) => {
    localRunningRef.current.add(stage);
    execDepthRef.current += 1;
    if (mountedRef.current) setIsExecuting(true);
  }, []);

  const endLocalRun = useCallback(
    (stage: TofuUiStageId) => {
      localRunningRef.current.delete(stage);
      execDepthRef.current = Math.max(0, execDepthRef.current - 1);
      if (mountedRef.current) setIsExecuting(execDepthRef.current > 0);
      bumpLedger();
    },
    [bumpLedger]
  );

  /** Cheap status read; seeds the ledger only where we have no local evidence. */
  const refresh = useCallback(async (): Promise<void> => {
    const sid = optionsRef.current.sessionId ?? null;
    const authToken = readAuthToken();
    if (!sid || !authToken) return;
    try {
      const res = await fetch(`${API_BASE}/api/tofu/${encodeURIComponent(sid)}/status`, {
        method: 'GET',
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (!res.ok) return;
      const body = (await res.json()) as { last_stage?: TofuStageResult | null } | null;
      const last = body && typeof body === 'object' ? body.last_stage : null;
      if (!last || typeof last !== 'object') return;
      const uiStage = uiStageFromBackend(asString(last.stage));
      if (!uiStage) return;
      // Never overwrite an observation made in this mount — server truth only fills gaps.
      if (Object.prototype.hasOwnProperty.call(resultsRef.current, uiStage)) return;
      if (uiStage === 'security') {
        // P2b: security outcome dicts carry no `ok` field — the verdict decides
        // (fail-closed: missing/unusable verdict counts as failed).
        const verdictRaw = (last as { verdict?: unknown }).verdict;
        const verdict = typeof verdictRaw === 'string' ? verdictRaw.trim().toLowerCase() : '';
        resultsRef.current[uiStage] = verdict && verdict !== 'fail' ? 'success' : 'failed';
      } else {
        resultsRef.current[uiStage] = last.ok === true ? 'success' : 'failed';
      }
      bumpLedger();
    } catch (err) {
      console.debug('[tofu] status refresh failed:', err);
    }
  }, [bumpLedger]);

  /** Delta flush-save payload: only files the editor knows about AND that changed. */
  const buildDeltaPayload = useCallback(
    (stage: TofuUiStageId): { entries: DeltaFile[]; oversize: boolean } => {
      let raw: Array<{ path: string; content: string }>;
      try {
        raw = optionsRef.current.getFiles() || [];
      } catch (err) {
        console.debug('[tofu] getFiles threw:', err);
        raw = [];
      }

      const known = new Map<string, string>();
      let unloaded = 0;
      for (const entry of raw) {
        if (!entry || !entry.path || entry.content === '') {
          // Unknown buffer: the sandbox copy stays authoritative for this path.
          unloaded += 1;
          continue;
        }
        known.set(entry.path, entry.content); // duplicate paths: last writer wins
      }
      if (unloaded > 0) {
        emitLog({
          stage: `tofu_${BACKEND_STAGE[stage]}`,
          status: 'info',
          message: `Skipping ${unloaded} file(s) not loaded in the editor — server-side copies kept.`,
        });
      }

      const entries: DeltaFile[] = [];
      let bytes = 0;
      known.forEach((content, path) => {
        if (sentFingerprintsRef.current.get(path) === fingerprint(content)) return;
        entries.push({ path, content });
        bytes += content.length;
      });

      if (entries.length > MAX_FILES || bytes > MAX_TOTAL_BYTES) {
        return { entries, oversize: true };
      }
      return { entries, oversize: false };
    },
    [emitLog]
  );

  const runStage = useCallback(
    async (stage: TofuUiStageId): Promise<boolean> => {
      const sid = optionsRef.current.sessionId ?? null;
      const authToken = readAuthToken();
      const backend = BACKEND_STAGE[stage];

      if (!sid || !authToken) {
        emitLog({
          stage: `tofu_${backend}`,
          status: 'error',
          message: 'No workspace session connected — cannot run OpenTofu stages.',
        });
        return false;
      }
      if (localRunningRef.current.has(stage)) return false;

      const gate = computeEligibility(
        resultsRef.current,
        localRunningRef.current,
        true,
        true,
        optionsRef.current.planApproval
      )[stage];
      if (!gate.enabled) {
        emitLog({
          stage: `tofu_${backend}`,
          status: 'info',
          message: gate.reason || `${LABELS[stage]} is not runnable right now.`,
        });
        return false;
      }

      beginLocalRun(stage);
      patchStage(stage, 'running');
      emitLog({ stage: `tofu_${backend}`, status: 'running', message: `Running tofu ${backend} …` });

      // P2b: the security endpoint takes NO request body — never upload files
      // and never touch sentFingerprintsRef for this stage.
      const { entries, oversize } =
        stage === 'security'
          ? { entries: [] as DeltaFile[], oversize: false }
          : buildDeltaPayload(stage);
      if (oversize) {
        emitLog({
          stage: `tofu_${backend}`,
          status: 'error',
          message: 'Editor payload exceeds the 500-file / 5 MB limit — stage not run.',
        });
        patchStage(stage, 'idle');
        endLocalRun(stage);
        return false;
      }

      const previousAttempt = attemptRef.current[stage] ?? 0;
      const attempt = Math.min(MAX_ATTEMPTS, previousAttempt + 1);
      attemptRef.current[stage] = attempt;

      const payload: Record<string, unknown> = { attempt };
      if (entries.length > 0) payload.files = entries;

      const controller = new AbortController();
      controllersRef.current.set(stage, controller);

      let ok = false;
      try {
        const res = await fetch(`${API_BASE}/api/tofu/${encodeURIComponent(sid)}/${backend}`, {
          method: 'POST',
          headers: {
            Authorization: `Bearer ${authToken}`,
            'Content-Type': 'application/json',
          },
          body: JSON.stringify(payload),
          signal: controller.signal,
        });

        if (res.ok) {
          let body: TofuStageResult | null = null;
          try {
            body = (await res.json()) as TofuStageResult;
          } catch (parseErr) {
            console.debug('[tofu] unreadable stage result:', parseErr);
          }

          if (!body || typeof body !== 'object') {
            recordOutcome(stage, 'failed');
            const message = `tofu ${backend} returned no parsable stage result (HTTP ${res.status}).`;
            patchStage(stage, 'failed', message);
            emitLog({ stage: `tofu_${backend}`, status: 'error', message });
          } else if (stage === 'security') {
            // P2b: the security outcome dict has no `ok` field — the verdict
            // drives everything. Unreadable verdicts fail closed.
            const raw = body as Record<string, unknown>;
            const verdict = parseSecurityVerdict(raw.verdict);
            const findings = Array.isArray(raw.findings) ? (raw.findings as SecurityFinding[]) : [];
            const warning = typeof raw.warning === 'string' ? (raw.warning as string) : null;

            rememberResult(stage, body);
            if (verdict === 'fail' || verdict === null) {
              setSecurityOutcome(verdict === null ? null : { verdict, findings, warning });
              const failure = describeSecurityFailure(body);
              recordOutcome(stage, 'failed');
              patchStage(stage, 'failed', failure);
              emitLog({ stage: `tofu_${backend}`, status: 'error', message: failure.split('\n')[0] });
            } else {
              // Backend D2: only 'fail' blocks — 'skip' passes WITH the warning.
              setSecurityOutcome({ verdict, findings, warning: verdict === 'skip' ? warning : null });
              attemptRef.current[stage] = 0;
              recordOutcome(stage, 'success');
              patchStage(stage, 'success');
              clearRepairFor(stage);
              emitLog({ stage: `tofu_${backend}`, status: 'success', message: describeSecuritySuccess(body) });
              if (verdict === 'skip' && warning) {
                // Honest disclosure: the server told us why it skipped.
                emitLog({ stage: `tofu_${backend}`, status: 'info', message: warning });
              }
              ok = true;
            }
          } else {
            // These buffers are now acknowledged by the sandbox.
            for (const sent of entries) {
              sentFingerprintsRef.current.set(sent.path, fingerprint(sent.content));
            }

            // VFY-1.4: publish the raw server verdict for the diagnostics/markers layer.
            rememberResult(stage, body);
            if (body.ok === true) {
              if (latestFailureRef.current && latestFailureRef.current.stage === stage) {
                rememberFailure(null);
              }
              clearRepairFor(stage);
            } else if (body.ok === false) {
              rememberFailure({ stage, result: body });
            }

            if (body.ok === true) {
              attemptRef.current[stage] = 0;
              recordOutcome(stage, 'success');
              patchStage(stage, 'success');
              emitLog({
                stage: `tofu_${backend}`,
                status: 'success',
                message: describeSuccess(backend, body),
              });
              ok = true;
            } else {
              const failure = renderFailure(body, backend);
              recordOutcome(stage, 'failed');
              patchStage(stage, 'failed', failure);
              const diagnostics = Array.isArray(body.diagnostics) ? body.diagnostics : [];
              const firstReported = diagnostics.find(
                (diag) => diag && typeof diag.message === 'string' && diag.message.trim()
              );
              emitLog({
                stage: `tofu_${backend}`,
                status: 'error',
                message:
                  firstReported && typeof firstReported.message === 'string'
                    ? firstReported.message
                    : failure.split('\n')[0],
              });
            }
          }
        } else {
          const message = await describeTransportError(res, backend);
          recordOutcome(stage, 'failed');
          patchStage(stage, 'failed', message);
          emitLog({ stage: `tofu_${backend}`, status: 'error', message });
        }
      } catch (err) {
        if (isAbortError(err)) {
          patchStage(stage, 'idle');
          emitLog({ stage: `tofu_${backend}`, status: 'info', message: 'Run cancelled.' });
        } else {
          const reason = err instanceof Error ? err.message : String(err);
          recordOutcome(stage, 'failed');
          patchStage(stage, 'failed', `Network error: ${reason}`);
          emitLog({ stage: `tofu_${backend}`, status: 'error', message: `Network error: ${reason}` });
        }
      } finally {
        controllersRef.current.delete(stage);
        endLocalRun(stage);
        void refresh().catch((err) => console.debug('[tofu] status refresh failed:', err));
      }

      return ok;
    },
    [
      beginLocalRun,
      buildDeltaPayload,
      clearRepairFor,
      emitLog,
      endLocalRun,
      patchStage,
      recordOutcome,
      refresh,
      rememberFailure,
      rememberResult,
      setSecurityOutcome,
    ]
  );

  const runAll = useCallback(async (): Promise<boolean> => {
    for (const stage of STAGE_ORDER) {
      attemptRef.current[stage] = 0;
    }
    cancelRequestedRef.current = false;

    let stoppedAt: TofuUiStageId | null = null;
    for (const stage of STAGE_ORDER) {
      if (cancelRequestedRef.current) {
        stoppedAt = stage;
        break;
      }
      const ok = await runStage(stage);
      if (!ok) {
        stoppedAt = stage;
        break;
      }
    }

    const finished = stoppedAt === null;
    emitLog({
      stage: 'tofu_pipeline',
      status: finished ? 'success' : 'error',
      message: finished
        ? 'Pipeline finished — all executed stages succeeded.'
        : `Pipeline stopped at ${stoppedAt ? LABELS[stoppedAt] : 'unknown stage'}.`,
    });
    return finished;
  }, [emitLog, runStage]);

  const cancel = useCallback(() => {
    cancelRequestedRef.current = true;
    controllersRef.current.forEach((controller) => {
      try {
        controller.abort();
      } catch (err) {
        console.debug('[tofu] abort failed:', err);
      }
    });
    controllersRef.current.clear();

    const interrupted = Array.from(localRunningRef.current);
    localRunningRef.current.clear();
    execDepthRef.current = 0;
    if (interrupted.length > 0 && mountedRef.current) {
      setStages((previous) =>
        previous.map((item) =>
          interrupted.includes(item.id as TofuUiStageId)
            ? { ...item, status: 'idle', errorLog: undefined }
            : item
        )
      );
      setIsExecuting(false);
      bumpLedger();
    }
    // Honesty: we can abort the client request, not the remote process.
    emitLog({
      stage: 'tofu_pipeline',
      status: 'info',
      message: 'Cancellation requested — the server-side stage may still finish.',
    });
  }, [bumpLedger, emitLog]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh, sessionId]);

  // --- Supplementary autonomous-mode WS mirror -----------------------------
  useEffect(() => {
    if (wsMirror === false) return undefined;
    if (typeof WebSocket === 'undefined') return undefined;
    if (!sessionId || !hasToken) return undefined;

    // No reconnect logic on purpose: REST is the source of truth, GeneratorUI
    // already owns the primary pipeline websocket, and blind retries here would
    // only produce reconnect storms against sessions that are not workflows.
    const proto = API_BASE.startsWith('https') ? 'wss' : 'ws';
    const host = API_BASE.replace(/^https?:\/\//, '');
    const url = `${proto}://${host}/api/workflow/${encodeURIComponent(sessionId)}/ws?token=${encodeURIComponent(
      token as string
    )}`;

    let socket: WebSocket;
    try {
      socket = new WebSocket(url);
    } catch (err) {
      console.debug('[tofu] WS mirror unavailable:', err);
      return undefined;
    }
    wsRef.current = socket;
    setWsMirrored(false);

    socket.onopen = () => {
      if (mountedRef.current) setWsMirrored(true);
    };

    socket.onerror = () => {
      if (mountedRef.current) setWsMirrored(false);
    };

    socket.onclose = () => {
      if (mountedRef.current) setWsMirrored(false);
    };

    socket.onmessage = (event: MessageEvent) => {
      const rawData = event && typeof event.data === 'string' ? event.data : '';
      if (!rawData) return;

      let frame: WsEnvelope;
      try {
        frame = JSON.parse(rawData) as WsEnvelope;
      } catch (err) {
        console.debug('[tofu] ignoring malformed WS frame:', err);
        return;
      }
      if (!frame || typeof frame !== 'object') return;

      if (frame.error) {
        // Silent degradation: the mirrored session may simply not be a workflow session.
        if (mountedRef.current) setWsMirrored(false);
        try {
          socket.close();
        } catch (err) {
          console.debug('[tofu] WS close after error frame failed:', err);
        }
        return;
      }
      if (frame.session_id !== sessionId) return;

      const data = frame.data && typeof frame.data === 'object' ? frame.data : {};
      const backendStage = asString(data.stage);
      const uiStage = uiStageFromBackend(backendStage);

      if (frame.type === 'stage_started') {
        if (!uiStage) return;
        if (localRunningRef.current.has(uiStage)) return; // our REST run owns the bar
        patchStage(uiStage, 'running');
        const attempt = toFiniteNumber(data.attempt);
        emitLog({
          stage: `tofu_${BACKEND_STAGE[uiStage]}`,
          status: 'info',
          message: `Autonomous pipeline: ${LABELS[uiStage]} started (attempt ${
            attempt === null ? 'n/a' : String(attempt)
          })`,
        });
        return;
      }

      if (frame.type === 'stage_finished') {
        if (!uiStage) return;
        // VFY-1.4: whichever driver ran it, a finished stage ends its repair loop.
        clearRepairFor(uiStage);
        if (localRunningRef.current.has(uiStage)) return;
        const duration = durationLabel(data.duration_ms);
        const exit = exitLabel(data.exit_code);
        if (data.ok === true) {
          attemptRef.current[uiStage] = 0;
          recordOutcome(uiStage, 'success');
          patchStage(uiStage, 'success');
          emitLog({
            stage: `tofu_${BACKEND_STAGE[uiStage]}`,
            status: 'success',
            message: `Autonomous ${LABELS[uiStage]} succeeded (exit ${exit}, ${duration} ms)`,
          });
        } else {
          const message = `Autonomous ${LABELS[uiStage]} failed (exit ${exit}, ${duration} ms)`;
          recordOutcome(uiStage, 'failed');
          patchStage(uiStage, 'failed', message);
          emitLog({
            stage: `tofu_${BACKEND_STAGE[uiStage]}`,
            status: 'error',
            message,
          });
        }
        return;
      }

      if (frame.type === 'diagnostics') {
        if (!uiStage) return;
        const found = toFiniteNumber(data.found);
        emitLog({
          stage: `tofu_${BACKEND_STAGE[uiStage]}`,
          status: 'info',
          message: `${found === null ? 0 : String(found)} diagnostic(s) reported for autonomous ${LABELS[uiStage]}`,
        });

        // VFY-1.4: the frame carries the actual problems — fold them into the
        // observable result so the editor can paint markers without polling.
        const items = Array.isArray(data.items) ? (data.items as StageDiagnostic[]) : [];
        if (items.length > 0) {
          const merged: TofuStageResult = {
            ...(lastResultsRef.current[uiStage] || {}),
            stage: backendStage,
            diagnostics: items,
          };
          rememberResult(uiStage, merged);
          // Autonomous diagnostics frames accompany failing runs; treat them as
          // the freshest failure evidence rather than inventing a verdict.
          rememberFailure({ stage: uiStage, result: merged });
        }
        return;
      }

      if (frame.type === 'repair_attempt') {
        if (!uiStage) return;
        const n = toFiniteNumber(data.n);
        emitLog({
          stage: `tofu_${BACKEND_STAGE[uiStage]}`,
          status: 'info',
          message: `LLM self-repair attempt #${n === null ? '?' : String(n)} targeting ${LABELS[uiStage]}`,
        });
        if (!localRunningRef.current.has(uiStage)) {
          patchStage(uiStage, 'running');
        }
        // VFY-1.4: surface the bounded self-repair budget for the stage chip.
        setRepair({
          stage: uiStage,
          attempt: n === null ? 1 : n,
          maxAttempts: REPAIR_MAX_ATTEMPTS_PER_STAGE,
        });
      }
    };

    return () => {
      socket.onopen = null;
      socket.onmessage = null;
      socket.onerror = null;
      socket.onclose = null;
      try {
        socket.close();
      } catch (err) {
        console.debug('[tofu] WS mirror cleanup failed:', err);
      }
      wsRef.current = null;
      if (mountedRef.current) setWsMirrored(false);
    };
  }, [
    clearRepairFor,
    emitLog,
    hasToken,
    patchStage,
    recordOutcome,
    rememberFailure,
    rememberResult,
    sessionId,
    token,
    wsMirror,
  ]);

  const eligibility = computeEligibility(
    resultsRef.current,
    localRunningRef.current,
    hasSession,
    hasToken,
    options.planApproval
  );

  // Derived, never stored twice: the diagnostics view always mirrors the newest
  // failure the server or the WS mirror showed us.
  const diagnostics: StageDiagnostic[] = latestFailure?.result.diagnostics ?? NO_DIAGNOSTICS;

  return {
    stages,
    isExecuting,
    ready,
    wsMirrored,
    eligibility,
    runStage,
    runAll,
    cancel,
    refresh,
    lastResults,
    diagnostics,
    repair,
    securityOutcome,
  };
}

export default useTofuStages;
