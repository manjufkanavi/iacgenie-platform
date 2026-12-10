// SPDX-License-Identifier: MPL-2.0
/**
 * Simulated apply — the entire Floci-backed apply story in ONE reusable component
 * (VFY-3.4 RUN B / B3).
 *
 * It mounts twice, identically:
 *   • inside `MonacoWorkspacePanel` (interactive: policy picker, log console,
 *     re-verify, destroy + auto-destroy countdown), and
 *   • inside `PipelineDetailView` with `readOnly` (results only, zero mutations).
 *
 * Honesty rules baked into every branch:
 *   - the SIMULATED watermark is always visible (shared badge component),
 *   - every statement names Floci, the local AWS emulator on :4566,
 *   - nothing here ever suggests a real cloud account was touched.
 *
 * Robustness rules: EVERY remote call goes through `services/simLifecycleService`
 * and is awaited inside a try/catch. Failures degrade to a calm inline note — they
 * never throw out of the component and never leave an unhandled rejection. The
 * workflow WebSocket is a supplementary mirror only; REST stays the truth.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ChangeEvent } from 'react';
import toast from 'react-hot-toast';
import {
  AlertCircle,
  Check,
  ChevronDown,
  ChevronUp,
  Clock,
  Layers,
  Loader2,
  Power,
  PowerOff,
  RefreshCw,
  Trash2,
  X,
} from 'lucide-react';
import { API_BASE } from '../apiBase';
import { localAuthService } from '../services/localAuthService';
import type { PlanDocument } from '../services/tofuPlanService';
import type { TofuStageResult } from '../hooks/useTofuStages';
import {
  destroySimResources,
  getSimPolicy,
  getSimStatus,
  listSimVariants,
  materializeSimTemplate,
  setSimPolicy,
  verifySimResources,
} from '../services/simLifecycleService';
import type {
  SimAbsenceItem,
  SimPolicyInfo,
  SimProfileId,
  SimRetentionState,
  SimVariant,
  SimVerifyItem,
  SimVerifyResult,
} from '../services/simLifecycleService';
import {
  SIM_WATERMARK_TOKEN,
  SimulatedWatermarkBadge,
  SimulatedWatermarkOverlay,
} from './SimulatedWatermarkBadge';

// ---------------------------------------------------------------------------
// Public props
// ---------------------------------------------------------------------------

export interface SimulatedApplySectionProps {
  sessionId?: string;
  /** PipelineDetailView: results only, zero mutations. */
  readOnly?: boolean;
  /** VFY-2.2 plan JSON (from tofuPlanService types). */
  planDoc?: PlanDocument | null;
  /** useTofuStages `lastResults.apply` (carries `.sim` once VFY-3 records it). */
  applyResult?: TofuStageResult | null;
  applyStageStatus?: 'idle' | 'running' | 'success' | 'failed';
  onAddLog?: (entry: { stage: string; status: string; message: string }) => void;
}

export interface SimApplyConfirmModalProps {
  open: boolean;
  sessionId?: string;
  planDoc?: PlanDocument | null;
  /** Human label for the effective profile, e.g. "floci-native". */
  profileLabel?: string;
  busy?: boolean;
  onConfirmed: () => void;
  onCancel: () => void;
}

// ---------------------------------------------------------------------------
// Constants + small pure helpers
// ---------------------------------------------------------------------------

const LOG_BUFFER_CAP = 200;
const STDOUT_STREAM_INTERVAL_MS = 25;
const COUNTDOWN_TICK_MS = 1000;
const RETENTION_POLL_ATTEMPTS = 5;
const RETENTION_POLL_INTERVAL_MS = 2000;
const SETTLE_REFRESH_DELAY_MS = 1500;

type SimPhase = 'never-applied' | 'applying' | 'applied' | 'retained' | 'destroyed' | 'failed';
type SimLogKind = 'info' | 'success' | 'warn' | 'error';
type BusyAction = 'enable' | 'disable' | 'materialize' | 'verify' | 'destroy' | null;

interface SimLogLine {
  id: number;
  ts: string;
  line: string;
  kind: SimLogKind;
}

interface SimVerifySummary {
  total: number;
  found_count: number;
  all_found: boolean;
}

const PROFILE_CHOICES: ReadonlyArray<{ id: SimProfileId; label: string }> = [
  { id: 'floci-native', label: 'floci-native — curated Floci-ready stack' },
  { id: 'transform', label: 'transform — rewrite provider to Floci, skip unsupported' },
  { id: 'plan-only', label: 'plan-only — full-fidelity plan, never apply' },
];

const PROFILE_IDS: SimProfileId[] = ['floci-native', 'transform', 'plan-only'];

const PHASE_META: Record<SimPhase, { label: string; className: string }> = {
  'never-applied': {
    label: 'Never applied',
    className: 'bg-slate-500/10 text-slate-500 dark:text-slate-400 border border-slate-400/30',
  },
  applying: {
    label: 'Applying (simulated)',
    className: 'bg-sky-500/10 text-sky-600 dark:text-sky-400 border border-sky-500/30 animate-pulse',
  },
  applied: {
    label: 'Applied in Floci',
    className: 'bg-indigo-500/10 text-indigo-600 dark:text-indigo-400 border border-indigo-500/30',
  },
  retained: {
    label: 'Retained · auto-destroy armed',
    className: 'bg-amber-500/10 text-amber-600 dark:text-amber-400 border border-amber-500/40',
  },
  destroyed: {
    label: 'Torn down',
    className: 'bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border border-emerald-500/30',
  },
  failed: {
    label: 'Failed',
    className: 'bg-red-500/10 text-red-600 dark:text-red-400 border border-red-500/30',
  },
};

const LOG_LINE_CLASS: Record<SimLogKind, string> = {
  info: 'text-slate-300',
  success: 'text-emerald-300',
  warn: 'text-amber-300',
  error: 'text-red-300',
};

const asRecord = (value: unknown): Record<string, unknown> | null =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;

const asRecords = (value: unknown): Record<string, unknown>[] =>
  Array.isArray(value)
    ? value.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    : [];

const asOptionalString = (value: unknown): string | null =>
  typeof value === 'string' ? value : null;

const asOptionalNumber = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

const pad2 = (value: number): string => String(Math.max(0, Math.floor(value))).padStart(2, '0');

const clockStamp = (date: Date): string =>
  `${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`;

const parseDate = (value?: string | null): Date | null => {
  if (!value) return null;
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
};

/** "01:59:59" past an hour, otherwise "05:09" — floored, never rounded up. */
const formatRemaining = (millis: number): string => {
  const totalSeconds = Math.max(0, Math.floor(millis / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  return hours >= 1
    ? `${pad2(hours)}:${pad2(minutes)}:${pad2(seconds)}`
    : `${pad2(minutes)}:${pad2(seconds)}`;
};

const headLine = (text?: string | null): string => {
  const lines = (text || '')
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
  return lines.length > 0 ? lines[0] : '';
};

const errorMessage = (err: unknown): string => {
  if (err instanceof Error && err.message) return err.message;
  if (typeof err === 'string' && err) return err;
  return 'unexpected failure';
};

/** Calm, blame-free inline note for any degraded sim call. */
const unavailableNote = (subject: string, err: unknown): string =>
  `${subject} unavailable — continuing without it (${errorMessage(err)}).`;

const normaliseProfile = (value: unknown): SimProfileId =>
  PROFILE_IDS.indexOf(value as SimProfileId) >= 0 ? (value as SimProfileId) : 'floci-native';

/** Tolerant reader for a `/sim-verify` shaped object arriving from any source. */
const readChecklist = (value: unknown): SimVerifyResult | null => {
  const obj = asRecord(value);
  if (!obj) return null;
  const items: SimVerifyItem[] = asRecords(obj.items)
    .map((row): SimVerifyItem | null => {
      const resource = typeof row.resource === 'string' ? row.resource : '';
      if (!resource) return null;
      const found = row.found === true ? true : row.found === false ? false : null;
      return {
        resource,
        expected: asOptionalString(row.expected),
        found,
        note: asOptionalString(row.note),
      };
    })
    .filter((item): item is SimVerifyItem => item !== null);
  const foundCount = items.filter((item) => item.found === true).length;
  const missingCount = items.filter((item) => item.found === false).length;
  return {
    session_id: asOptionalString(obj.session_id) ?? undefined,
    schema_version: asOptionalNumber(obj.schema_version) ?? undefined,
    checked_at: asOptionalString(obj.checked_at) ?? undefined,
    endpoint: asOptionalString(obj.endpoint) ?? undefined,
    items,
    total: asOptionalNumber(obj.total) ?? items.length,
    found_count: asOptionalNumber(obj.found_count) ?? foundCount,
    missing_count: asOptionalNumber(obj.missing_count) ?? missingCount,
    all_found:
      typeof obj.all_found === 'boolean'
        ? obj.all_found
        : items.length > 0 && missingCount === 0,
  };
};

/** Tolerant reader for the embedded `<sim-status state>` lifecycle blob. */
const readLifecycle = (value: unknown): SimRetentionState | null => {
  const obj = asRecord(value);
  if (!obj) return null;
  const artifacts = Array.isArray(obj.artifacts) ? obj.artifacts : [];
  return {
    schema_version: asOptionalNumber(obj.schema_version) ?? undefined,
    session_id: asOptionalString(obj.session_id) ?? undefined,
    status: typeof obj.status === 'string' ? obj.status : 'none',
    applied_at: asOptionalString(obj.applied_at),
    retention_hours: asOptionalNumber(obj.retention_hours),
    destroy_due_at: asOptionalString(obj.destroy_due_at),
    verify: readChecklist(obj.verify),
    artifacts,
    destroy: asRecord(obj.destroy),
  };
};

interface SimApplyPayload {
  profile?: string;
  simTarget?: string;
  endpoint?: string;
  skipped?: number | null;
  kept?: number | null;
  lifecycle: SimRetentionState | null;
}

/**
 * Pull the `sim` block off an apply stage result.
 *
 * `TofuStageResult` only grows its `sim` member in VFY-3.4 RUN C, so this reads it
 * through a record cast (an intentional internal cast — the public prop type stays
 * the hook's own) and validates every field defensively.
 */
const readApplyPayload = (result?: TofuStageResult | null): SimApplyPayload | null => {
  const obj = asRecord(result);
  if (!obj) return null;
  const raw = asRecord(obj.sim);
  if (!raw) return null;
  return {
    profile: asOptionalString(raw.profile) ?? undefined,
    simTarget: asOptionalString(raw.sim_target) ?? undefined,
    endpoint: asOptionalString(raw.endpoint) ?? undefined,
    skipped: asOptionalNumber(raw.skipped),
    kept: asOptionalNumber(raw.kept),
    lifecycle: readLifecycle(raw.lifecycle),
  };
};

/** Duplicate of the service's six-line token read (kept local: the mirror socket
 *  must survive even when the service module is stubbed out in tests). */
const readBearerToken = (): string | null => {
  try {
    const token = localAuthService.getAuthToken();
    if (token) return token;
  } catch (err) {
    console.debug('[sim] auth service lookup failed:', err);
  }
  try {
    return localStorage.getItem('iacgenie_token');
  } catch (err) {
    console.debug('[sim] localStorage unavailable:', err);
    return null;
  }
};

const socketUrlFor = (sessionId: string, token: string): string => {
  const protocol = API_BASE.startsWith('https') ? 'wss' : 'ws';
  const host = API_BASE.replace(/^https?:\/\//, '');
  return `${protocol}://${host}/api/workflow/${encodeURIComponent(sessionId)}/ws?token=${encodeURIComponent(token)}`;
};

// ---------------------------------------------------------------------------
// Confirm modal (exported — MonacoWorkspacePanel gates discrete apply clicks)
// ---------------------------------------------------------------------------

const CATEGORY_CHIPS: Record<string, { glyph: string; className: string; word: string }> = {
  add: { glyph: '+', className: 'bg-emerald-500/10 text-emerald-600 dark:text-emerald-400', word: 'create' },
  change: { glyph: '~', className: 'bg-amber-500/10 text-amber-600 dark:text-amber-400', word: 'update' },
  destroy: { glyph: '−', className: 'bg-red-500/10 text-red-600 dark:text-red-400', word: 'delete' },
};

export function SimApplyConfirmModal({
  open,
  sessionId,
  planDoc = null,
  profileLabel,
  busy = false,
  onConfirmed,
  onCancel,
}: SimApplyConfirmModalProps) {
  useEffect(() => {
    if (!open) return undefined;
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onCancel();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, onCancel]);

  const buckets = useMemo(() => {
    const resources = planDoc && Array.isArray(planDoc.resources) ? planDoc.resources : [];
    const adds = resources.filter((row) => row.category === 'add');
    const changes = resources.filter((row) => row.category === 'change');
    const destroys = resources.filter((row) => row.category === 'destroy');
    const quiet = resources.length - adds.length - changes.length - destroys.length;
    return { resources, adds, changes, destroys, quiet };
  }, [planDoc]);

  if (!open) return null;

  const summary = planDoc?.resource_summary;
  const hasResources = buckets.resources.length > 0;
  const truncated = planDoc?.resources_truncated === true;
  const emptyPlan = !planDoc || (!hasResources && !summary);

  const rows: Array<{ key: string; address: string; category: keyof typeof CATEGORY_CHIPS }> = [];
  buckets.adds.forEach((row) => rows.push({ key: `add-${row.address}`, address: row.address, category: 'add' }));
  buckets.changes.forEach((row) =>
    rows.push({ key: `change-${row.address}`, address: row.address, category: 'change' })
  );
  buckets.destroys.forEach((row) =>
    rows.push({ key: `destroy-${row.address}`, address: row.address, category: 'destroy' })
  );

  return (
    <div
      data-testid="sim-confirm-modal"
      title={SIM_WATERMARK_TOKEN}
      role="dialog"
      aria-modal="true"
      aria-labelledby="sim-confirm-title"
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 backdrop-blur-sm px-4"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onCancel();
      }}
    >
      <div className="w-full max-w-lg rounded-xl border border-amber-500/30 bg-white dark:bg-slate-900 shadow-2xl">
        <div className="flex items-start gap-2 px-4 pt-4">
          <div className="min-w-0">
            <h2 id="sim-confirm-title" className="text-sm font-bold text-slate-800 dark:text-slate-100">
              Confirm simulated apply
            </h2>
            <p className="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
              Session{' '}
              <span className="font-mono">{sessionId ? sessionId : '(unbound)'}</span>
              {profileLabel ? ` · profile ${profileLabel}` : ''}
            </p>
          </div>
        </div>

        <div className="px-4 pt-3">
          <div className="flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2">
            <SimulatedWatermarkBadge compact />
            <p className="text-[11px] text-slate-600 dark:text-slate-300">
              This apply runs against <strong>Floci (local AWS emulator :4566)</strong> — no real
              cloud resources are created.
            </p>
          </div>
        </div>

        <div className="px-4 py-3 max-h-72 overflow-y-auto">
          {emptyPlan ? (
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              No plan document loaded — the server apply gate will refuse without an approved plan.
            </p>
          ) : (
            <div className="space-y-2">
              <p className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">
                Planned actions
                {hasResources ? (
                  <span className="ml-2 font-normal text-slate-500 dark:text-slate-400">
                    <span className="text-emerald-600 dark:text-emerald-400">
                      {buckets.adds.length} create
                    </span>{' '}
                    ·{' '}
                    <span className="text-amber-600 dark:text-amber-400">
                      {buckets.changes.length} update
                    </span>{' '}
                    ·{' '}
                    <span className="text-red-600 dark:text-red-400">
                      {buckets.destroys.length} delete
                    </span>
                  </span>
                ) : null}
              </p>
              <ul data-testid="sim-confirm-actions" className="divide-y divide-slate-200 dark:divide-slate-800 rounded-md border border-slate-200 dark:border-slate-800">
                {rows.map((row) => {
                  const chip = CATEGORY_CHIPS[row.category];
                  return (
                    <li key={row.key} className="flex items-center gap-2 px-2 py-1.5">
                      <span
                        className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-bold ${chip.className}`}
                      >
                        {chip.glyph} {chip.word}
                      </span>
                      <span className="font-mono text-[11px] text-slate-700 dark:text-slate-200 truncate">
                        {row.address}
                      </span>
                    </li>
                  );
                })}
              </ul>

              {buckets.quiet > 0 && (
                <p className="text-[10px] text-slate-500 dark:text-slate-400">
                  + {buckets.quiet} unchanged / read-only entr{buckets.quiet === 1 ? 'y' : 'ies'} — nothing to do.
                </p>
              )}

              {!hasResources && summary && (
                <p className="text-[11px] text-slate-500 dark:text-slate-400">
                  Per-resource detail is not loaded; the plan summary promises{' '}
                  <span className="font-mono">
                    +{summary.add} / ~{summary.change} / −{summary.destroy}
                  </span>{' '}
                  across {summary.total} resource(s).
                </p>
              )}

              {truncated && (
                <p className="flex items-start gap-1.5 text-[10px] text-amber-600 dark:text-amber-400">
                  <AlertCircle size={12} className="mt-0.5 shrink-0" />
                  Resource list truncated by the server — the enumeration above is incomplete.
                </p>
              )}
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-slate-200 dark:border-slate-800 px-4 py-3">
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="px-3 py-1.5 text-xs font-semibold rounded-md border border-slate-200 dark:border-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 transition-colors"
          >
            Cancel
          </button>
          <button
            type="button"
            data-testid="sim-apply-confirm"
            onClick={onConfirmed}
            disabled={busy}
            className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-amber-500 text-white hover:bg-amber-600 active:scale-95 transition-all disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {busy ? <Loader2 size={12} className="animate-spin" /> : null}
            {busy ? 'Applying…' : 'Apply (simulated)'}
          </button>
        </div>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// The section
// ---------------------------------------------------------------------------

export default function SimulatedApplySection({
  sessionId,
  readOnly = false,
  planDoc = null,
  applyResult = null,
  applyStageStatus,
  onAddLog,
}: SimulatedApplySectionProps) {
  const [policy, setPolicy] = useState<SimPolicyInfo | null>(null);
  const [policyNote, setPolicyNote] = useState<string>('');
  const [statusNote, setStatusNote] = useState<string>('');
  const [actionNote, setActionNote] = useState<string>('');
  /** '' == not read yet; the server verdict replaces it on the first snapshot. */
  const [retentionStatus, setRetentionStatus] = useState<string>('');
  const [retention, setRetention] = useState<SimRetentionState | null>(null);
  const [adoptedLifecycle, setAdoptedLifecycle] = useState<SimRetentionState | null>(null);
  const [verifiedChecklist, setVerifiedChecklist] = useState<SimVerifyResult | null>(null);
  const [summaryOverride, setSummaryOverride] = useState<SimVerifySummary | null>(null);
  const [absenceItems, setAbsenceItems] = useState<SimAbsenceItem[] | null>(null);
  const [tornDown, setTornDown] = useState<boolean>(false);
  const [proofNote, setProofNote] = useState<string>('');
  const [variants, setVariants] = useState<SimVariant[]>([]);
  const [variantNote, setVariantNote] = useState<string>('');
  const [profile, setProfile] = useState<SimProfileId>('floci-native');
  const [variant, setVariant] = useState<string>('simple');
  const [busy, setBusy] = useState<BusyAction>(null);
  const [destroyArmed, setDestroyArmed] = useState<boolean>(false);
  const [logs, setLogs] = useState<SimLogLine[]>([]);
  const [collapsed, setCollapsed] = useState<boolean>(true);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const logSeqRef = useRef(0);
  const logSinkRef = useRef(onAddLog);
  const consoleRef = useRef<HTMLDivElement | null>(null);
  const streamTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const streamedRef = useRef<TofuStageResult | null>(null);
  const stageStatusRef = useRef<'idle' | 'running' | 'success' | 'failed' | null>(null);
  const socketRef = useRef<WebSocket | null>(null);
  const expiryHandledRef = useRef(false);
  const activitySeenRef = useRef(false);

  useEffect(() => {
    logSinkRef.current = onAddLog;
  }, [onAddLog]);

  /** Ring-buffered console line + mirrored into the host panel's log sink. */
  const pushLog = useCallback((line: string, kind: SimLogKind = 'info') => {
    const stamp = clockStamp(new Date());
    logSeqRef.current += 1;
    const id = logSeqRef.current;
    setLogs((previous) => {
      const next = [...previous, { id, ts: stamp, line, kind }];
      return next.length > LOG_BUFFER_CAP ? next.slice(next.length - LOG_BUFFER_CAP) : next;
    });
    const sink = logSinkRef.current;
    if (sink) {
      sink({
        stage: 'apply',
        status: kind === 'error' ? 'error' : kind === 'warn' ? 'info' : kind,
        message: line,
      });
    }
  }, []);

  // Autoscroll the console to the newest line.
  useEffect(() => {
    const node = consoleRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [logs]);

  const refreshStatus = useCallback(async (): Promise<void> => {
    if (!sessionId) return;
    try {
      const snapshot = await getSimStatus(sessionId);
      setRetentionStatus(snapshot.status);
      setRetention(snapshot.state);
      setStatusNote('');
      if (snapshot.status === 'destroyed') setTornDown(true);
    } catch (err) {
      setStatusNote(unavailableNote('Lifecycle state', err));
      console.debug('[sim] status lookup degraded:', err);
    }
  }, [sessionId]);

  // Resolve the server policy + retention state whenever the session changes.
  useEffect(() => {
    if (!sessionId) {
      setPolicy(null);
      setPolicyNote('No session bound yet — simulated apply arms itself with a workspace session.');
      setRetentionStatus('none');
      setRetention(null);
      return undefined;
    }
    let cancelled = false;
    const load = async (): Promise<void> => {
      try {
        const info = await getSimPolicy(sessionId);
        if (cancelled) return;
        setPolicy(info);
        setPolicyNote('');
        setProfile(normaliseProfile(info.sim_profile_id));
      } catch (err) {
        if (cancelled) return;
        setPolicy(null);
        setPolicyNote(unavailableNote('Server policy', err));
        console.debug('[sim] policy lookup degraded:', err);
      }
      try {
        const snapshot = await getSimStatus(sessionId);
        if (cancelled) return;
        setRetentionStatus(snapshot.status);
        setRetention(snapshot.state);
        setStatusNote('');
        if (snapshot.status === 'destroyed') setTornDown(true);
      } catch (err) {
        if (cancelled) return;
        setStatusNote(unavailableNote('Lifecycle state', err));
        console.debug('[sim] status lookup degraded:', err);
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [sessionId]);

  // Template catalogue powers the floci-native variant chooser (writer mode only).
  useEffect(() => {
    if (readOnly || !sessionId || profile !== 'floci-native') return undefined;
    let cancelled = false;
    const load = async (): Promise<void> => {
      try {
        const catalogue = await listSimVariants(sessionId);
        if (cancelled) return;
        setVariants(catalogue);
        setVariantNote('');
        if (catalogue.length > 0) {
          setVariant((current) =>
            catalogue.some((entry) => entry.id === current) ? current : catalogue[0].id
          );
        }
      } catch (err) {
        if (cancelled) return;
        setVariants([]);
        setVariantNote(unavailableNote('Template catalogue', err));
        console.debug('[sim] template catalogue degraded:', err);
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [readOnly, sessionId, profile]);

  // Stage transitions narrate themselves into the console.
  useEffect(() => {
    if (!applyStageStatus) return;
    const previous = stageStatusRef.current;
    if (previous === applyStageStatus) return;
    stageStatusRef.current = applyStageStatus;
    if (previous === null) return; // first paint is silence, not news
    if (applyStageStatus === 'running') {
      pushLog('[sim] simulated apply started — target Floci (local AWS emulator)…');
    } else if (applyStageStatus === 'failed') {
      const reason =
        headLine(applyResult?.stderr_tail) || headLine(applyResult?.stdout_tail) || 'see the stage log';
      pushLog(`[sim] simulated apply failed — ${reason}`, 'error');
    } else if (applyStageStatus === 'success') {
      pushLog('[sim] apply stage finished — consult the Floci checklist below.');
    }
  }, [applyStageStatus, applyResult, pushLog]);

  // Stream a freshly recorded apply result into the console, line by line.
  useEffect(() => {
    if (!applyResult || applyResult.ok !== true) return undefined;
    if (streamedRef.current === applyResult) return undefined;
    streamedRef.current = applyResult;

    // The retention/state row is written asynchronously server-side: re-read it
    // promptly and once more after it settles. REST stays the truth either way.
    void refreshStatus();
    const settleTimer = setTimeout(() => {
      void refreshStatus();
    }, SETTLE_REFRESH_DELAY_MS);

    const payload = readApplyPayload(applyResult);
    if (payload) {
      if (payload.lifecycle) setAdoptedLifecycle(payload.lifecycle);
      if (payload.profile) {
        pushLog(
          `[sim] effective profile: ${payload.profile}${payload.endpoint ? ` · endpoint ${payload.endpoint}` : ''}`
        );
      }
      if (payload.kept != null || payload.skipped != null) {
        pushLog(
          `transform profile: kept ${payload.kept ?? 0}, skipped ${payload.skipped ?? 0} (unsupported by Floci)`
        );
      }
    }

    const rawLines = (applyResult.stdout_tail || '')
      .split('\n')
      .filter((line) => line.trim().length > 0);
    const completionIndex = rawLines.findIndex((line) => line.startsWith('Apply complete!'));
    const streamLines = completionIndex === -1 ? rawLines : rawLines.slice(0, completionIndex);
    const completionLine =
      completionIndex === -1
        ? '[sim] Apply complete! Simulated resources are recorded in Floci (local AWS emulator) — no real cloud.'
        : rawLines[completionIndex];

    if (streamTimerRef.current) clearInterval(streamTimerRef.current);
    let cursor = 0;
    streamTimerRef.current = setInterval(() => {
      if (cursor >= streamLines.length) {
        if (streamTimerRef.current) {
          clearInterval(streamTimerRef.current);
          streamTimerRef.current = null;
        }
        pushLog(completionLine, 'success');
        return;
      }
      pushLog(streamLines[cursor]);
      cursor += 1;
    }, STDOUT_STREAM_INTERVAL_MS);

    return () => {
      clearTimeout(settleTimer);
      if (streamTimerRef.current) {
        clearInterval(streamTimerRef.current);
        streamTimerRef.current = null;
      }
    };
  }, [applyResult, pushLog, refreshStatus]);

  // Belt-and-braces: never leak the streaming timer across unmounts.
  useEffect(
    () => () => {
      if (streamTimerRef.current) clearInterval(streamTimerRef.current);
    },
    []
  );

  // Supplementary mirror socket (REST stays the truth).
  const handleFrame = useCallback(
    (raw: unknown): void => {
      try {
        const frame = asRecord(typeof raw === 'string' ? JSON.parse(raw) : raw);
        if (!frame) return;
        const frameSession = typeof frame.session_id === 'string' ? frame.session_id : null;
        if (sessionId && frameSession && frameSession !== sessionId) return;
        const type = typeof frame.type === 'string' ? frame.type : '';
        const data = asRecord(frame.data) ?? {};

        if (type === 'sim_update') {
          if (data.event === 'sim_apply_recorded') {
            setRetentionStatus((current) =>
              current === 'destroyed' || current === 'destroy_in_progress' ? current : 'retained'
            );
            const due = asOptionalString(data.due);
            if (due) setAdoptedLifecycle((current) => ({ ...(current ?? { status: 'retained' }), destroy_due_at: due, status: 'retained' }));
            const verify = asRecord(data.verify);
            if (verify) {
              const total = asOptionalNumber(verify.total);
              const found = asOptionalNumber(verify.found_count);
              const allFound = typeof verify.all_found === 'boolean' ? verify.all_found : null;
              if (total != null || found != null || allFound != null) {
                setSummaryOverride({
                  total: total ?? 0,
                  found_count: found ?? 0,
                  all_found: allFound ?? (total != null && found === total),
                });
              }
            }
            pushLog(
              `[sim] apply recorded in Floci${due ? ` — auto-destroy scheduled for ${due}` : ''}.`,
              'success'
            );
            return;
          }
          const profileName = asOptionalString(data.profile);
          const kept = asOptionalNumber(data.kept_count);
          const skipped = asOptionalNumber(data.skipped);
          if (profileName || kept != null || skipped != null) {
            pushLog(`transform profile: kept ${kept ?? 0}, skipped ${skipped ?? 0} (unsupported by Floci)`);
          }
          return;
        }

        if (type === 'simulate_destroyed') {
          setTornDown(true);
          setDestroyArmed(false);
          setProofNote('Torn down — namespace empty (broadcast proof).');
          pushLog('[sim] teardown broadcast received — the Floci stack is gone.', 'success');
          void refreshStatus();
          return;
        }

        if ((type === 'stage_started' || type === 'stage_finished') && data.stage === 'apply') {
          pushLog(
            type === 'stage_started'
              ? '[sim] apply stage started (server).'
              : '[sim] apply stage finished (server).'
          );
        }
      } catch (err) {
        console.debug('[sim] ignored malformed mirror frame:', err);
      }
    },
    [sessionId, pushLog, refreshStatus]
  );

  useEffect(() => {
    if (!sessionId) return undefined;
    let socket: WebSocket | null = null;
    try {
      const token = readBearerToken();
      if (!token) {
        console.debug('[sim] no bearer token — skipping the workflow mirror socket');
        return undefined;
      }
      socket = new WebSocket(socketUrlFor(sessionId, token));
      socket.onmessage = (event: MessageEvent) => handleFrame(event.data);
      socket.onerror = () => {
        console.debug('[sim] workflow mirror socket error — ignoring (REST stays truth)');
        socketRef.current = null;
      };
      socket.onclose = () => {
        console.debug('[sim] workflow mirror socket closed');
        socketRef.current = null;
      };
      socketRef.current = socket;
    } catch (err) {
      console.debug('[sim] workflow mirror unavailable:', err);
      socketRef.current = null;
    }
    return () => {
      if (socket) {
        try {
          socket.onmessage = null;
          socket.onerror = null;
          socket.onclose = null;
          socket.close();
        } catch (err) {
          console.debug('[sim] mirror socket close failed:', err);
        }
      }
      socketRef.current = null;
    };
  }, [sessionId, handleFrame]);

  // Derived view: server retention wins, the apply payload fills the gaps.
  const view = useMemo(() => {
    const lifecycle = adoptedLifecycle;
    const status = tornDown
      ? 'destroyed'
      : retentionStatus || (lifecycle ? lifecycle.status : '') || (retention ? retention.status : '') || 'none';
    const dueIso =
      (lifecycle && lifecycle.destroy_due_at) || (retention && retention.destroy_due_at) || null;
    const hours = (lifecycle && lifecycle.retention_hours) ?? (retention ? retention.retention_hours : null);
    const appliedAt = (lifecycle && lifecycle.applied_at) || (retention ? retention.applied_at : null);
    const checklist =
      verifiedChecklist ?? readChecklist(lifecycle ? lifecycle.verify : null) ?? readChecklist(retention ? retention.verify : null);
    return { status, dueIso, hours, appliedAt, checklist };
  }, [tornDown, retentionStatus, adoptedLifecycle, retention, verifiedChecklist]);

  const phase: SimPhase = useMemo(() => {
    if (applyStageStatus === 'running') return 'applying';
    if (tornDown || view.status === 'destroyed') return 'destroyed';
    if (view.status === 'retained' || view.status === 'destroy_in_progress') return 'retained';
    if (applyStageStatus === 'failed') return 'failed';
    if (applyResult && applyResult.ok === true) return 'applied';
    return 'never-applied';
  }, [applyStageStatus, applyResult, tornDown, view.status]);

  // Auto-expand the first time real simulated activity shows up.
  useEffect(() => {
    if (activitySeenRef.current) return;
    if (phase !== 'never-applied' || view.status !== 'none' || retention) {
      activitySeenRef.current = true;
      setCollapsed(false);
    }
  }, [phase, view.status, retention]);

  const dueDate = useMemo(() => parseDate(view.dueIso), [view.dueIso]);
  const remainingMs = dueDate ? dueDate.getTime() - nowMs : null;
  const showCountdown =
    view.status === 'retained' && !tornDown && remainingMs !== null && remainingMs > 0;

  // Tick only while a live countdown is meaningful (and never in readOnly).
  useEffect(() => {
    if (readOnly) return undefined;
    if (view.status !== 'retained') return undefined;
    if (!dueDate || dueDate.getTime() <= Date.now()) return undefined;
    const timer = setInterval(() => setNowMs(Date.now()), COUNTDOWN_TICK_MS);
    return () => clearInterval(timer);
  }, [readOnly, view.status, dueDate]);

  // Deadline blown -> ask the server what happened, politely, five times.
  useEffect(() => {
    if (readOnly || !sessionId) return undefined;
    if (view.status !== 'retained' || tornDown) {
      expiryHandledRef.current = false;
      return undefined;
    }
    if (!dueDate || dueDate.getTime() > Date.now()) return undefined;
    if (expiryHandledRef.current) return undefined;
    expiryHandledRef.current = true;
    pushLog('retention expired — waiting for server GC…', 'warn');

    const previousStatus = view.status;
    let attempts = 0;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | null = null;

    const poll = async (): Promise<void> => {
      attempts += 1;
      let changed = false;
      try {
        const snapshot = await getSimStatus(sessionId);
        if (stopped) return;
        setRetentionStatus(snapshot.status);
        setRetention(snapshot.state);
        changed = snapshot.status !== previousStatus;
      } catch (err) {
        console.debug('[sim] retention poll degraded:', err);
      }
      if (changed || attempts >= RETENTION_POLL_ATTEMPTS) return;
      timer = setTimeout(() => {
        void poll();
      }, RETENTION_POLL_INTERVAL_MS);
    };

    timer = setTimeout(() => {
      void poll();
    }, RETENTION_POLL_INTERVAL_MS);

    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, [readOnly, sessionId, view.status, tornDown, dueDate, pushLog]);

  // --- writers -------------------------------------------------------------

  const handlePolicyChange = async (target: 'floci' | 'none'): Promise<void> => {
    if (!sessionId || busy) return;
    setBusy(target === 'floci' ? 'enable' : 'disable');
    setActionNote('');
    try {
      await setSimPolicy(
        sessionId,
        target === 'floci' ? { sim_target: 'floci', sim_profile_id: profile } : { sim_target: 'none' }
      );
      setPolicy((current) =>
        current
          ? {
              ...current,
              sim_target: target,
              sim_enabled: target === 'floci',
              sim_profile_id: target === 'floci' ? profile : null,
            }
          : current
      );
      pushLog(
        target === 'floci'
          ? `[sim] simulated apply armed — intent profile ${profile} (Floci only).`
          : '[sim] simulation disarmed — apply refuses anything but a plan.',
        target === 'floci' ? 'success' : 'info'
      );
      toast.success(target === 'floci' ? 'Simulated apply armed for Floci.' : 'Simulation disarmed.');
    } catch (err) {
      const note = unavailableNote('Policy update', err);
      setActionNote(note);
      pushLog(`[sim] ${note}`, 'error');
      toast.error('Could not update the simulation policy.');
    } finally {
      setBusy(null);
    }
  };

  const handleMaterialize = async (): Promise<void> => {
    if (!sessionId || busy) return;
    setBusy('materialize');
    setActionNote('');
    try {
      await materializeSimTemplate(sessionId, variant);
      setActionNote(`Template “${variant}” materialized into the sandbox (main.tf/tfvars rewritten).`);
      pushLog(`[sim] template “${variant}” materialized into the sandbox.`, 'success');
      toast.success(`Template “${variant}” staged in the sandbox.`);
    } catch (err) {
      const note = unavailableNote('Template materialization', err);
      setActionNote(note);
      pushLog(`[sim] ${note}`, 'error');
      toast.error('Could not materialize the template.');
    } finally {
      setBusy(null);
    }
  };

  const handleReverify = async (): Promise<void> => {
    if (!sessionId || busy) return;
    setBusy('verify');
    setActionNote('');
    try {
      const fresh = await verifySimResources(sessionId);
      setVerifiedChecklist(fresh);
      setSummaryOverride(null);
      pushLog(
        `[sim] re-verified against Floci: ${fresh.found_count}/${fresh.total} found${
          fresh.all_found ? ' — all present' : ` — ${fresh.missing_count} missing`
        }.`,
        fresh.all_found ? 'success' : 'warn'
      );
    } catch (err) {
      const note = unavailableNote('Verification', err);
      setActionNote(note);
      pushLog(`[sim] ${note}`, 'error');
    } finally {
      setBusy(null);
    }
  };

  const handleDestroy = async (): Promise<void> => {
    if (!sessionId || busy) return;
    setBusy('destroy');
    setActionNote('');
    try {
      const descriptor = await destroySimResources(sessionId);
      const completed =
        descriptor.ok === true || descriptor.already_destroyed === true || descriptor.status === 'destroyed';
      if (!completed) {
        throw new Error(descriptor.reason || 'the server reported the teardown did not complete');
      }
      setTornDown(true);
      setDestroyArmed(false);
      setAbsenceItems(descriptor.absence ? descriptor.absence.items : null);
      setProofNote(
        descriptor.already_destroyed === true
          ? 'Already torn down — the Floci namespace holds nothing.'
          : 'Torn down — namespace empty (all_gone=true proof)'
      );
      const released = descriptor.resources_destroyed;
      pushLog(
        `[sim] Floci stack torn down${released != null ? ` (${released} resource(s) released)` : ''} — absence proof: ${
          descriptor.absence && descriptor.absence.all_gone ? 'namespace empty' : 'partial evidence'
        }.`,
        'success'
      );
      toast.success('Simulated stack torn down — Floci namespace proven empty.');
      void refreshStatus();
    } catch (err) {
      const note = unavailableNote('Teardown', err);
      setActionNote(note);
      pushLog(`[sim] teardown failed — ${errorMessage(err)}`, 'error');
      toast.error('Teardown failed — the stack is untouched.');
    } finally {
      setBusy(null);
    }
  };

  const handleProfilePick = (event: ChangeEvent<HTMLSelectElement>): void => {
    setProfile(normaliseProfile(event.target.value));
  };

  const handleVariantPick = (event: ChangeEvent<HTMLSelectElement>): void => {
    setVariant(event.target.value);
  };

  // --- presentation inputs --------------------------------------------------

  const absenceLookup = useMemo(() => {
    const map: Record<string, boolean> = {};
    (absenceItems ?? []).forEach((item) => {
      map[item.resource] = item.present;
    });
    return map;
  }, [absenceItems]);

  const checklist = view.checklist;
  const counts = summaryOverride
    ? {
        total: summaryOverride.total,
        found: summaryOverride.found_count,
        missing: Math.max(0, summaryOverride.total - summaryOverride.found_count),
        allFound: summaryOverride.all_found,
      }
    : checklist
    ? {
        total: checklist.total,
        found: checklist.found_count,
        missing: checklist.missing_count,
        allFound: checklist.all_found,
      }
    : null;

  const planTotals = planDoc && planDoc.resource_summary ? planDoc.resource_summary : null;
  const notes = [policyNote, statusNote, variantNote, actionNote].filter((note) => note.length > 0);
  const phaseMeta = PHASE_META[phase];

  return (
    <section
      data-testid="sim-section"
      aria-label={SIM_WATERMARK_TOKEN}
      className="relative shrink-0 border-t border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/85"
    >
      <SimulatedWatermarkOverlay />

      {/* Honesty banner — always visible, collapsed or not. */}
      <div
        data-testid="sim-watermark-banner"
        className="relative z-10 flex flex-wrap items-center gap-2 px-4 pt-2.5"
      >
        <SimulatedWatermarkBadge />
        <span className="text-[11px] text-slate-500 dark:text-slate-400">
          Simulated apply — Floci local AWS emulator (:4566). No real cloud is touched.
        </span>
        {tornDown && (
          <span
            data-testid="sim-torn-down-note"
            className="text-[11px] font-semibold text-emerald-600 dark:text-emerald-400"
          >
            {proofNote || 'Torn down — namespace empty (all_gone=true proof)'}
          </span>
        )}
      </div>

      {/* Collapsible header */}
      <div className="relative z-10 flex items-center gap-2 px-4 h-10 select-none">
        <button
          type="button"
          onClick={() => setCollapsed((open) => !open)}
          aria-expanded={!collapsed}
          className="flex items-center gap-1.5 text-xs font-bold text-slate-700 dark:text-slate-300 hover:text-[var(--color-brand-primary)] transition-colors"
        >
          {collapsed ? <ChevronDown size={15} /> : <ChevronUp size={15} />}
          Simulated apply
        </button>
        <span className={`px-2 py-0.5 rounded-full text-[10px] font-bold ${phaseMeta.className}`}>
          {phaseMeta.label}
        </span>
        {collapsed && notes.length > 0 && (
          <span
            data-testid="sim-inline-note"
            className="flex min-w-0 items-center gap-1.5 text-[10px] text-slate-500 dark:text-slate-400"
            title={notes.join('\n')}
          >
            <AlertCircle size={11} className="shrink-0 text-amber-500" />
            <span className="truncate">{notes[0]}</span>
          </span>
        )}

        <div className="flex-1" />
        {view.appliedAt && (
          <span className="text-[10px] text-slate-400 dark:text-slate-500">
            applied {view.appliedAt}
          </span>
        )}
      </div>

      {collapsed ? null : (
        <div className="relative z-10 border-t border-slate-200 dark:border-slate-800 max-h-[42vh] overflow-y-auto px-4 py-3 space-y-3">
          {/* Server-resolved policy */}
          <p
            data-testid="sim-policy-line"
            className="font-mono text-[11px] text-slate-500 dark:text-slate-400"
          >
            {policy
              ? `Server-resolved policy: target=${policy.sim_target} · profile=${
                  policy.sim_profile_id ?? 'unset'
                } · sim enabled=${policy.sim_enabled ? 'yes' : 'no'}`
              : policyNote || 'Reading the server-resolved policy…'}
          </p>

          {notes.length > 0 && (
            <div className="space-y-1">
              {notes.map((note) => (
                <p
                  key={note}
                  className="flex items-start gap-1.5 text-[11px] text-slate-500 dark:text-slate-400"
                >
                  <AlertCircle size={12} className="mt-0.5 shrink-0 text-amber-500" />
                  {note}
                </p>
              ))}
            </div>
          )}

          {/* Profile picker + writer controls (mutually exclusive with readOnly) */}
          {!readOnly && (
            <div className="space-y-2 rounded-lg border border-slate-200 dark:border-slate-800 px-3 py-2">
              <div className="flex flex-wrap items-center gap-2">
                <label
                  htmlFor="sim-profile-select"
                  className="text-[11px] font-semibold text-slate-600 dark:text-slate-300"
                >
                  Simulation profile
                </label>
                <select
                  id="sim-profile-select"
                  data-testid="sim-profile-select"
                  value={profile}
                  onChange={handleProfilePick}
                  disabled={busy !== null}
                  className="px-2 py-1 text-[11px] rounded-md border border-slate-200 dark:border-slate-800 bg-transparent text-slate-700 dark:text-slate-200 focus:outline-none focus:ring-1 focus:ring-amber-500/40"
                >
                  {PROFILE_CHOICES.map((choice) => (
                    <option key={choice.id} value={choice.id}>
                      {choice.label}
                    </option>
                  ))}
                </select>

                {profile === 'floci-native' && (
                  <>
                    <select
                      data-testid="sim-variant-select"
                      value={variant}
                      onChange={handleVariantPick}
                      disabled={busy !== null}
                      className="px-2 py-1 text-[11px] rounded-md border border-slate-200 dark:border-slate-800 bg-transparent text-slate-700 dark:text-slate-200"
                      title="Curated Floci-ready stack to stage in the sandbox"
                    >
                      {variants.length === 0 ? (
                        <option value={variant}>{variant}</option>
                      ) : (
                        variants.map((entry) => (
                          <option key={entry.id} value={entry.id}>
                            {entry.id}
                            {entry.description ? ` — ${entry.description}` : ''}
                          </option>
                        ))
                      )}
                    </select>
                    <button
                      type="button"
                      data-testid="sim-materialize-btn"
                      onClick={() => void handleMaterialize()}
                      disabled={busy !== null}
                      className="flex items-center gap-1.5 px-2 py-1 text-[11px] font-semibold rounded-md border border-slate-200 dark:border-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 transition-colors"
                    >
                      {busy === 'materialize' ? (
                        <Loader2 size={12} className="animate-spin" />
                      ) : (
                        <Layers size={12} />
                      )}
                      Materialize template into sandbox
                    </button>
                  </>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  data-testid="sim-enable-btn"
                  onClick={() => void handlePolicyChange('floci')}
                  disabled={busy !== null}
                  className="flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-semibold rounded-md bg-amber-500 text-white hover:bg-amber-600 active:scale-95 disabled:opacity-50 disabled:cursor-not-allowed transition-all"
                >
                  {busy === 'enable' ? <Loader2 size={12} className="animate-spin" /> : <Power size={12} />}
                  Enable simulated apply (Floci)
                </button>
                <button
                  type="button"
                  data-testid="sim-disable-btn"
                  onClick={() => void handlePolicyChange('none')}
                  disabled={busy !== null}
                  className="flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-semibold rounded-md border border-slate-200 dark:border-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 transition-colors"
                >
                  <PowerOff size={12} />
                  Disable (back to none)
                </button>
              </div>

              <p className="text-[10px] italic text-slate-400 dark:text-slate-500">
                The server enforces the profile deterministically at apply time (fail-closed
                guard); this picker provisions the session&apos;s intent.
              </p>
            </div>
          )}

          {/* Live console */}
          <div className="space-y-1">
            <p className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">
              Simulated apply log
            </p>
            <div
              data-testid="sim-log-console"
              ref={consoleRef}
              className="max-h-40 overflow-auto rounded-md border border-slate-200 dark:border-slate-800 bg-slate-950 px-2.5 py-2 font-mono text-[11px] leading-relaxed"
            >
              {logs.length === 0 ? (
                <p className="text-slate-500">quiet — no simulated activity recorded yet.</p>
              ) : (
                logs.map((entry) => (
                  <p key={entry.id} className={LOG_LINE_CLASS[entry.kind]}>
                    <span className="mr-2 text-slate-600">{entry.ts}</span>
                    {entry.line}
                  </p>
                ))
              )}
            </div>
          </div>

          {/* Post-apply checklist (ground truth from Floci) */}
          {checklist && counts && (
            <div data-testid="sim-checklist" className="space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-slate-500/10 text-slate-600 dark:text-slate-300">
                  {counts.found}/{counts.total} found
                </span>
                {counts.allFound ? (
                  <span
                    data-testid="sim-checklist-verdict"
                    className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-emerald-500/10 text-emerald-600 dark:text-emerald-400"
                  >
                    all verified in Floci
                  </span>
                ) : (
                  <span
                    data-testid="sim-checklist-verdict"
                    className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-red-500/10 text-red-600 dark:text-red-400"
                  >
                    {counts.missing} missing
                  </span>
                )}
                {!readOnly && (
                  <button
                    type="button"
                    data-testid="sim-reverify-btn"
                    onClick={() => void handleReverify()}
                    disabled={busy !== null}
                    className="flex items-center gap-1 px-2 py-0.5 text-[11px] font-semibold rounded-md border border-slate-200 dark:border-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 transition-colors"
                  >
                    {busy === 'verify' ? (
                      <Loader2 size={12} className="animate-spin" />
                    ) : (
                      <RefreshCw size={12} />
                    )}
                    Re-verify against Floci
                  </button>
                )}
              </div>

              <ul className="divide-y divide-slate-200 dark:divide-slate-800 rounded-md border border-slate-200 dark:border-slate-800">
                {checklist.items.map((item) => {
                  const absentKnown = Object.prototype.hasOwnProperty.call(absenceLookup, item.resource)
                    ? absenceLookup[item.resource]
                    : undefined;
                  const gone = tornDown && absentKnown !== true;
                  return (
                    <li
                      key={item.resource}
                      data-testid={`sim-check-item-${item.resource}`}
                      className="flex items-center gap-2 px-2 py-1.5"
                    >
                      {item.found === true ? (
                        <Check size={13} className="text-emerald-500 shrink-0" />
                      ) : item.found === false ? (
                        <X size={13} className="text-red-500 shrink-0" />
                      ) : (
                        <span className="text-slate-400 dark:text-slate-500 shrink-0 font-mono text-[11px]">
                          ~
                        </span>
                      )}
                      <span
                        className={`font-mono text-[11px] truncate ${
                          gone
                            ? 'line-through text-slate-400 dark:text-slate-500'
                            : 'text-slate-700 dark:text-slate-200'
                        }`}
                      >
                        {item.resource}
                      </span>
                      {item.expected && (
                        <span className="font-mono text-[10px] text-slate-400 dark:text-slate-500 truncate">
                          {item.expected}
                        </span>
                      )}
                      <div className="flex-1" />
                      {gone ? (
                        <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-emerald-500/10 text-emerald-600 dark:text-emerald-400">
                          GONE
                        </span>
                      ) : absentKnown === true ? (
                        <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-amber-500/10 text-amber-600 dark:text-amber-400">
                          STILL PRESENT
                        </span>
                      ) : item.found === true ? (
                        <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-emerald-500/10 text-emerald-600 dark:text-emerald-400">
                          FOUND
                        </span>
                      ) : item.found === false ? (
                        <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-red-500/10 text-red-600 dark:text-red-400">
                          MISSING
                        </span>
                      ) : (
                        <span className="text-[10px] text-slate-400 dark:text-slate-500">
                          {item.note || 'derived configuration resource'}
                        </span>
                      )}
                    </li>
                  );
                })}
              </ul>

              {checklist.items.length === 0 && (
                <p className="text-[11px] text-slate-500 dark:text-slate-400">
                  Nothing to enumerate yet — Floci reported an empty inventory for this session.
                </p>
              )}
            </div>
          )}

          {/* Retention countdown + teardown (writers only) */}
          {!readOnly && (
            <div className="space-y-2">
              {showCountdown && remainingMs !== null && (
                <p
                  data-testid="sim-countdown"
                  className="flex items-center gap-1.5 text-[11px] font-semibold text-amber-600 dark:text-amber-400"
                >
                  <Clock size={12} />
                  auto-destroy in {formatRemaining(remainingMs)}
                </p>
              )}

              {view.status === 'retained' && !tornDown && !destroyArmed && (
                <button
                  type="button"
                  data-testid="sim-destroy-btn"
                  onClick={() => setDestroyArmed(true)}
                  className="flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-semibold rounded-md border border-red-300 dark:border-red-500/40 text-red-600 dark:text-red-400 hover:bg-red-500/10 transition-colors"
                >
                  <Trash2 size={12} />
                  Destroy simulated stack
                </button>
              )}

              {destroyArmed && !tornDown && (
                <div
                  data-testid="sim-destroy-bar"
                  className="flex flex-wrap items-center gap-2 rounded-md border border-red-300 dark:border-red-500/40 bg-red-500/5 px-2.5 py-1.5"
                >
                  <span className="text-[11px] text-slate-600 dark:text-slate-300">
                    Tears down the Floci stack now and proves the namespace empty.
                  </span>
                  <div className="flex-1" />
                  <button
                    type="button"
                    data-testid="sim-destroy-cancel"
                    onClick={() => setDestroyArmed(false)}
                    disabled={busy !== null}
                    className="px-2 py-1 text-[11px] font-semibold rounded-md border border-slate-200 dark:border-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 transition-colors"
                  >
                    Keep it
                  </button>
                  <button
                    type="button"
                    data-testid="sim-destroy-confirm"
                    onClick={() => void handleDestroy()}
                    disabled={busy !== null}
                    className="flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-semibold rounded-md bg-red-500 text-white hover:bg-red-600 active:scale-95 disabled:opacity-50 transition-all"
                  >
                    {busy === 'destroy' ? <Loader2 size={12} className="animate-spin" /> : <Trash2 size={12} />}
                    Yes, tear it down
                  </button>
                </div>
              )}

              {tornDown && !absenceItems && (
                <p className="text-[11px] text-slate-500 dark:text-slate-400">
                  Torn down — no per-resource absence receipt was retained for this session.
                </p>
              )}
            </div>
          )}

          {/* Read-only retention narration (PipelineDetailView) */}
          {readOnly && view.status !== 'none' && (
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              {tornDown || view.status === 'destroyed'
                ? 'Torn down — the Floci namespace was emptied; nothing persists.'
                : `Retained in Floci${
                    view.hours != null ? ` for ${view.hours}h` : ''
                  }${
                    dueDate
                      ? ` — auto-destroy due ${dueDate.toISOString()}${
                          remainingMs !== null && remainingMs > 0
                            ? ` (${formatRemaining(remainingMs)} left)`
                            : ''
                        }`
                      : ''
                  }.`}
            </p>
          )}

          {/* Pending plan hint (nothing applied yet) */}
          {phase === 'never-applied' && planTotals && (
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              Approved plan waits at{' '}
              <span className="font-mono">
                +{planTotals.add} / ~{planTotals.change} / −{planTotals.destroy}
              </span>{' '}
              — confirming apply sends it to Floci only.
            </p>
          )}
        </div>
      )}
    </section>
  );
}
