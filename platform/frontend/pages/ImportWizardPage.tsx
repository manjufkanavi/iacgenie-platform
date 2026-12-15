// SPDX-License-Identifier: MPL-2.0
/**
 * `/import` — F6.6 brownfield import wizard: Connect -> Discover -> Generate -> Review -> Adopt.
 *
 * The wizard mirrors the `/api/import/...` contract and degrades HONESTLY: a failing
 * request renders its own message behind a Retry, an empty answer renders guidance, and
 * neither ever invents resources. The safety rails stay visible on purpose — diff-first,
 * `prevent_destroy` + `ignore_changes = all` ON by default, and imports are never applied.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  AlertTriangle,
  Box,
  Check,
  Database,
  FolderOpen,
  Globe,
  Radar,
  Server,
  ShieldCheck,
  Zap,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import { motion } from 'framer-motion';
import Badge from '../ui/Badge';
import Button from '../ui/Button';
import { EmptyState } from '../ui/EmptyState';
import FilterBar from '../ui/FilterBar';
import Input from '../ui/Input';
import Modal from '../ui/Modal';
import Select from '../ui/Select';
import Spinner from '../ui/Spinner';
import { DiffPanel } from '../pipeline/DiffPanel';
import type { DiffResource } from '../pipeline/DiffPanel';
import { importService } from '../importService';
import type {
  AdoptResult,
  GuardOptions,
  ImportSession,
  InventoryItem,
  ResidualSummary,
} from '../importService';
import { useProjectStore } from '../store/useProjectStore';

// ─────────────────────────────────────────────────────────────
// Pure helpers (exported so the contract can be tested directly)
// ─────────────────────────────────────────────────────────────

export type ImportStep = 'connect' | 'discover' | 'generate' | 'review' | 'adopt';

export const STEP_ORDER: ReadonlyArray<ImportStep> = [
  'connect',
  'discover',
  'generate',
  'review',
  'adopt',
];

const STEP_LABELS: Record<ImportStep, string> = {
  connect: 'Connect',
  discover: 'Discover',
  generate: 'Generate',
  review: 'Review',
  adopt: 'Adopt',
};

const ROLE_ARN_PATTERN = /^arn:aws:iam::\d+:role\/[\w+=,.@/-]+$/;

export const isValidRoleArn = (value: string): boolean => ROLE_ARN_PATTERN.test(value.trim());

const INVALID_ROLE_ARN_HINT =
  'Enter a valid IAM role ARN, e.g. arn:aws:iam::123456789012:role/import-role';

const DEFAULT_REGIONS_INPUT = 'us-east-1';

/** Comma-separated regions -> cleaned list (empties dropped, order preserved). */
export const parseRegions = (raw: string): string[] =>
  raw
    .split(',')
    .map((region) => region.trim())
    .filter((region) => region.length > 0);

/**
 * The generator leaves whatever `tofu plan` could not reconcile; those leftovers are
 * presented through the house DiffPanel as synthetic import-block rows. Zero counts are
 * omitted so a converged plan yields no rows at all.
 */
export function mapResidualToDiffResources(
  summary?: ResidualSummary | null,
  sessionId?: string
): DiffResource[] {
  if (!summary) return [];
  const owner = sessionId ?? 'session';
  const kinds: Array<{ key: keyof ResidualSummary; action: DiffResource['action'] }> = [
    { key: 'create', action: 'create' },
    { key: 'update', action: 'update' },
    { key: 'destroy', action: 'destroy' },
  ];

  return kinds.reduce<DiffResource[]>((rows, { key, action }) => {
    const count = summary[key];
    if (typeof count !== 'number' || !Number.isFinite(count) || count <= 0) return rows;
    rows.push({
      address: `residual.import.${owner}.${key}`,
      type: 'import_block',
      name: key,
      action,
      provider: 'aws',
    });
    return rows;
  }, []);
}

const POLLED_STATUSES_TERMINAL: ReadonlyArray<ImportSession['status']> = [
  'review_ready',
  'adopted',
  'failed',
];

const POLL_INTERVAL_MS = 3000;
const MAX_POLL_ATTEMPTS = 60;

type LoadStatus = 'idle' | 'loading' | 'ready' | 'error';

const toMessage = (error: unknown, fallback: string): string =>
  error instanceof Error && error.message ? error.message : fallback;

const truncateId = (id: string): string => (id.length > 12 ? `${id.slice(0, 12)}…` : id);

const suggestedBranchName = (sessionId: string): string => `migration/import-${sessionId.slice(0, 8)}`;

// ─────────────────────────────────────────────────────────────
// Small presentational pieces owned by this screen
// ─────────────────────────────────────────────────────────────

interface FailureNoticeProps {
  title: string;
  detail: string;
  testId: string;
  onRetry: () => void;
  retryLabel?: string;
  alternateLabel?: string;
  onAlternate?: () => void;
}

/** Red-bordered panel: the request failed. Always offers a way forward. */
function FailureNotice({
  title,
  detail,
  testId,
  onRetry,
  retryLabel = 'Retry',
  alternateLabel,
  onAlternate,
}: FailureNoticeProps): React.ReactElement {
  return (
    <div
      data-testid={testId}
      className="rounded-xl border border-red-200 bg-red-50 p-5 dark:border-red-900/60 dark:bg-red-950/30"
    >
      <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex items-start gap-3">
          <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-red-600" aria-hidden="true" />
          <div>
            <h2 className="font-semibold text-red-800 dark:text-red-200">{title}</h2>
            <p className="mt-1 text-sm text-red-700 dark:text-red-300">{detail}</p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="secondary" className="min-h-[44px]" onClick={onRetry}>
            {retryLabel}
          </Button>
          {alternateLabel && onAlternate && (
            <Button variant="ghost" className="min-h-[44px]" onClick={onAlternate}>
              {alternateLabel}
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}

interface StageRailProps {
  stages: Array<{ key: string; label: string; state: 'done' | 'active' | 'todo'; note?: string }>;
}

function StageRail({ stages }: StageRailProps): React.ReactElement {
  return (
    <ol className="space-y-3" data-testid="import-stage-rail">
      {stages.map((stage) => (
        <li key={stage.key} className="flex items-start gap-3">
          <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center">
            {stage.state === 'done' && <Check className="h-4 w-4 text-emerald-600" aria-hidden="true" />}
            {stage.state === 'active' && (
              <Spinner size="xs" className="text-indigo-600" aria-label="Working" />
            )}
            {stage.state === 'todo' && (
              <span className="h-2.5 w-2.5 rounded-full border border-slate-300" aria-hidden="true" />
            )}
          </span>
          <span className="min-w-0">
            <span
              className={`block text-sm ${
                stage.state === 'todo' ? 'text-slate-400' : 'font-medium text-slate-700 dark:text-slate-200'
              }`}
            >
              {stage.label}
            </span>
            {stage.note && <span className="mt-0.5 block text-xs text-slate-500 dark:text-slate-400">{stage.note}</span>}
          </span>
        </li>
      ))}
    </ol>
  );
}

interface StatChipProps {
  label: string;
  value: number;
  tone: 'created' | 'updated' | 'residual';
}

function StatChip({ label, value, tone }: StatChipProps): React.ReactElement {
  const tones: Record<StatChipProps['tone'], string> = {
    created: 'border-emerald-200 bg-emerald-50 text-emerald-700',
    updated: 'border-blue-200 bg-blue-50 text-blue-700',
    residual: 'border-red-200 bg-red-50 text-red-700',
  };
  return (
    <span
      data-testid={`import-stat-${tone}`}
      className={`inline-flex min-h-[44px] items-center gap-2 rounded-lg border px-3 py-2 text-xs font-semibold sm:min-h-0 ${tones[tone]}`}
    >
      {label}
      <span className="text-base font-black tabular-nums">{value}</span>
    </span>
  );
}

// ─── Per-step ETA + indeterminate progress (backend-polling steps) ───────────

const formatElapsed = (totalSeconds: number): string => {
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return minutes > 0 ? `${minutes}m ${seconds}s` : `${seconds}s`;
};

interface PollingProgressProps {
  /** Human estimate of the typical duration, e.g. '~30s' or '~1m'. */
  etaLabel: string;
  testId?: string;
}

/**
 * Indeterminate progress bar (animated sweep) plus an ETA hint and an elapsed-time
 * counter that ticks up once per second. Rendered only while the step polls the backend.
 */
function PollingProgress({
  etaLabel,
  testId = 'import-polling-progress',
}: PollingProgressProps): React.ReactElement {
  const [elapsedSeconds, setElapsedSeconds] = useState(0);

  useEffect(() => {
    setElapsedSeconds(0);
    const timer = setInterval(() => setElapsedSeconds((current) => current + 1), 1000);
    return () => clearInterval(timer);
  }, []);

  return (
    <div className="mt-4" data-testid={testId}>
      <div className="flex items-center justify-between text-xs font-medium text-slate-500 dark:text-slate-400">
        <span>{`Estimated time remaining: ${etaLabel}`}</span>
        <span className="tabular-nums" data-testid={`${testId}-elapsed`}>
          {`Elapsed: ${formatElapsed(elapsedSeconds)}`}
        </span>
      </div>
      <div
        className="mt-2 h-1 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-700"
        role="progressbar"
        aria-label="Working"
        aria-valuetext={`In progress — about ${etaLabel} remaining`}
      >
        <div className="h-full w-1/3 animate-pulse rounded-full bg-brand-primary" />
      </div>
    </div>
  );
}

// ─── Discovery result icons: one glyph per resource family ───────────────────

type ResourceTone = 'compute' | 'storage' | 'network';

interface ResourceIconRule {
  pattern: RegExp;
  icon: LucideIcon;
  tone: ResourceTone | null;
}

/** Order matters: database-ish names are matched before generic 'instance' names. */
const RESOURCE_ICON_RULES: ReadonlyArray<ResourceIconRule> = [
  { pattern: /rds|database|dynamo|aurora|elasticache/i, icon: Database, tone: 'storage' },
  { pattern: /bucket|storage|ebs|volume|snapshot/i, icon: Database, tone: 'storage' },
  { pattern: /s3/i, icon: FolderOpen, tone: 'storage' },
  { pattern: /vpc|network|subnet|nat|load.?balanc/i, icon: Globe, tone: 'network' },
  { pattern: /lambda|function/i, icon: Zap, tone: 'compute' },
  { pattern: /instance|\bvm\b/i, icon: Server, tone: 'compute' },
];

const RESOURCE_TONE_CLASSES: Record<ResourceTone, string> = {
  compute: 'text-blue-600',
  storage: 'text-emerald-600',
  network: 'text-purple-600',
};

const resolveResourceIcon = (
  item: InventoryItem
): { icon: LucideIcon; toneClass: string } => {
  const haystack = `${item.resource_type} ${item.service}`;
  for (const rule of RESOURCE_ICON_RULES) {
    if (rule.pattern.test(haystack)) {
      return {
        icon: rule.icon,
        toneClass: rule.tone ? RESOURCE_TONE_CLASSES[rule.tone] : 'text-slate-400',
      };
    }
  }
  return { icon: Box, toneClass: 'text-slate-400' };
};

/** Small category-colored glyph rendered before each discovered resource type. */
function ResourceTypeIcon({ item }: { item: InventoryItem }): React.ReactElement {
  const { icon: Icon, toneClass } = resolveResourceIcon(item);
  return (
    <Icon
      className={`h-4 w-4 shrink-0 ${toneClass}`}
      data-testid={`import-resource-icon-${item.id}`}
      aria-hidden="true"
    />
  );
}

interface StepRailProps {
  currentStep: ImportStep;
  furthestIndex: number;
  onSelect: (step: ImportStep) => void;
}

/** Numbered rail: finished steps carry a Check, future steps are inert. */
function StepRail({ currentStep, furthestIndex, onSelect }: StepRailProps): React.ReactElement {
  return (
    <ol data-testid="import-stepper" className="flex items-center gap-2 overflow-x-auto pb-1">
      {STEP_ORDER.map((step, index) => {
        const isCurrent = step === currentStep;
        const isFinished = index < furthestIndex;
        const reachable = index <= furthestIndex;

        return (
          <React.Fragment key={step}>
            {index > 0 && <span className="h-px w-6 shrink-0 bg-slate-200 sm:w-10" aria-hidden="true" />}
            <li className="shrink-0">
              <button
                type="button"
                disabled={!reachable}
                onClick={() => onSelect(step)}
                aria-current={isCurrent ? 'step' : undefined}
                data-testid={`import-step-tab-${step}`}
                className={`flex min-h-[44px] items-center gap-2 rounded-lg px-2 py-1.5 text-sm transition-colors ${
                  reachable ? 'hover:bg-slate-50' : 'cursor-not-allowed opacity-60'
                }`}
              >
                <span
                  className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-full border text-xs font-bold ${
                    isFinished
                      ? 'border-emerald-500 bg-emerald-500 text-white'
                      : isCurrent
                        ? 'border-indigo-600 bg-indigo-600 text-white'
                        : 'border-slate-300 bg-white text-slate-500 dark:text-slate-400'
                  }`}
                >
                  {isFinished ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : index + 1}
                </span>
                <span
                  className={`whitespace-nowrap ${
                    isCurrent ? 'font-semibold text-indigo-700' : 'text-slate-500 dark:text-slate-400'
                  }`}
                >
                  {STEP_LABELS[step]}
                </span>
              </button>
            </li>
          </React.Fragment>
        );
      })}
    </ol>
  );
}

// ─────────────────────────────────────────────────────────────
// The wizard
// ─────────────────────────────────────────────────────────────

const GUARD_ROWS: Array<{ id: string; label: string; description: string; key: keyof GuardOptions }> = [
  {
    id: 'import-guard-prevent-destroy',
    label: 'prevent_destroy = true',
    description:
      'OpenTofu will refuse to destroy these resources while adoption guards are on — relax deliberately, later.',
    key: 'prevent_destroy',
  },
  {
    id: 'import-guard-ignore-changes',
    label: 'ignore_changes = all',
    description:
      'Attribute drift is ignored in plans until guards are relaxed progressively (observe -> guard -> manage).',
    key: 'ignore_changes_all',
  },
];

const ImportWizardPage: React.FC = () => {
  const navigate = useNavigate();
  const currentProjectId = useProjectStore((state) => state.currentProjectId);

  // ── Wizard position ───────────────────────────────────────────────────────
  const [step, setStep] = useState<ImportStep>('connect');
  const [furthestIndex, setFurthestIndex] = useState(0);
  const [session, setSession] = useState<ImportSession | null>(null);

  // ── Step 1 · Connect ──────────────────────────────────────────────────────
  const [roleArn, setRoleArn] = useState('');
  const [externalId, setExternalId] = useState('');
  const [regionsInput, setRegionsInput] = useState(DEFAULT_REGIONS_INPUT);
  const [credentialLabel, setCredentialLabel] = useState('');
  const [arnAttempted, setArnAttempted] = useState(false);
  const [connectBusy, setConnectBusy] = useState(false);
  const [connectError, setConnectError] = useState<string | null>(null);

  // ── Step 2 · Discover ─────────────────────────────────────────────────────
  const [inventory, setInventory] = useState<InventoryItem[]>([]);
  const [inventoryStatus, setInventoryStatus] = useState<LoadStatus>('idle');
  const [inventoryError, setInventoryError] = useState<string | null>(null);
  const [inventoryReloadToken, setInventoryReloadToken] = useState(0);
  const [serviceFilter, setServiceFilter] = useState('all');
  const [searchTerm, setSearchTerm] = useState('');
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set<string>());
  const [selectionBusy, setSelectionBusy] = useState(false);

  // ── Step 3 · Generate ─────────────────────────────────────────────────────
  const [residualSummary, setResidualSummary] = useState<ResidualSummary | null>(null);
  const [generateError, setGenerateError] = useState<string | null>(null);
  const [generateReloadToken, setGenerateReloadToken] = useState(0);
  const generationStartedRef = useRef(false);

  // ── Step 4 · Review ───────────────────────────────────────────────────────
  const [artifactStatus, setArtifactStatus] = useState<LoadStatus>('idle');
  const [artifactError, setArtifactError] = useState<string | null>(null);
  const [artifactReloadToken, setArtifactReloadToken] = useState(0);
  const [guards, setGuards] = useState<GuardOptions>({
    prevent_destroy: true,
    ignore_changes_all: true,
  });
  const [adoptDialogOpen, setAdoptDialogOpen] = useState(false);
  const [branchName, setBranchName] = useState('');

  // ── Step 5 · Adopt ────────────────────────────────────────────────────────
  const [adoptResult, setAdoptResult] = useState<AdoptResult | null>(null);
  const [adoptBusy, setAdoptBusy] = useState(false);
  const [adoptError, setAdoptError] = useState<string | null>(null);

  const goTo = useCallback((next: ImportStep) => {
    setStep(next);
    setFurthestIndex((current) => Math.max(current, STEP_ORDER.indexOf(next)));
  }, []);

  const stepIndex = STEP_ORDER.indexOf(step);

  // ── Derived inventory views ───────────────────────────────────────────────
  const orderedItems = useMemo(
    () =>
      [...inventory].sort((left, right) =>
        left.service === right.service
          ? left.resource_type.localeCompare(right.resource_type)
          : left.service.localeCompare(right.service)
      ),
    [inventory]
  );

  const services = useMemo(
    () => Array.from(new Set(inventory.map((item) => item.service))).sort(),
    [inventory]
  );

  const visibleItems = useMemo(() => {
    const needle = searchTerm.trim().toLowerCase();
    return orderedItems.filter((item) => {
      if (serviceFilter !== 'all' && item.service !== serviceFilter) return false;
      if (!needle) return true;
      const haystack = [item.resource_type, item.cloud_id, ...Object.entries(item.tags).flat()]
        .join(' ')
        .toLowerCase();
      return haystack.includes(needle);
    });
  }, [orderedItems, serviceFilter, searchTerm]);

  const allVisibleSelected =
    visibleItems.length > 0 && visibleItems.every((item) => selectedIds.has(item.id));

  const residualRows = useMemo(
    () => mapResidualToDiffResources(residualSummary, session?.id),
    [residualSummary, session?.id]
  );

  // ── Step 1 · Connect handler ──────────────────────────────────────────────
  const handleConnect = useCallback(async () => {
    setArnAttempted(true);
    if (!currentProjectId || !isValidRoleArn(roleArn)) return;

    setConnectBusy(true);
    setConnectError(null);
    try {
      const created = await importService.createImportSession(currentProjectId, {
        role_arn: roleArn.trim(),
        ...(externalId.trim() ? { external_id: externalId.trim() } : {}),
        regions: parseRegions(regionsInput),
        ...(credentialLabel.trim() ? { credential_label: credentialLabel.trim() } : {}),
      });
      setSession(created);
      goTo('discover');
    } catch (error) {
      setConnectError(toMessage(error, 'Could not reach the import API.'));
    } finally {
      setConnectBusy(false);
    }
  }, [currentProjectId, roleArn, externalId, regionsInput, credentialLabel, goTo]);

  // ── Step 2 · Discover loader ──────────────────────────────────────────────
  useEffect(() => {
    if (step !== 'discover' || !session) return undefined;

    let cancelled = false;
    setInventoryStatus('loading');
    setInventoryError(null);

    importService
      .getImportInventory(session.id)
      .then((payload) => {
        if (cancelled) return;
        const items = Array.isArray(payload.items) ? payload.items : [];
        setInventory(items);
        setSelectedIds(new Set(items.filter((item) => item.selected).map((item) => item.id)));
        setServiceFilter('all');
        setSearchTerm('');
        setInventoryStatus('ready');
      })
      .catch((error) => {
        if (cancelled) return;
        setInventory([]);
        setSelectedIds(new Set<string>());
        setInventoryError(toMessage(error, 'Discovery failed.'));
        setInventoryStatus('error');
      });

    return () => {
      cancelled = true;
    };
  }, [step, session?.id, inventoryReloadToken]);

  const toggleItem = useCallback((itemId: string) => {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (next.has(itemId)) next.delete(itemId);
      else next.add(itemId);
      return next;
    });
  }, []);

  const toggleAllVisible = useCallback(() => {
    setSelectedIds((current) => {
      const next = new Set(current);
      const selectEvery = !visibleItems.every((item) => next.has(item.id));
      visibleItems.forEach((item) => {
        if (selectEvery) next.add(item.id);
        else next.delete(item.id);
      });
      return next;
    });
  }, [visibleItems]);

  /** Persisting the selection is best-effort; the journey continues either way. */
  const handleDiscoverContinue = useCallback(async () => {
    if (!session) return;
    setSelectionBusy(true);
    try {
      await importService.updateSelection(session.id, Array.from(selectedIds));
    } catch {
      // Generation re-reads the session, so a lost selection write must not strand the user.
    } finally {
      setSelectionBusy(false);
    }
    goTo('generate');
  }, [session, selectedIds, goTo]);

  // ── Step 3 · Generate: start once, then poll ──────────────────────────────
  useEffect(() => {
    if (step !== 'generate' || !session) return undefined;
    if (generationStartedRef.current) return undefined;
    generationStartedRef.current = true;

    let cancelled = false;
    let attempts = 0;
    let timer: ReturnType<typeof setInterval> | null = null;

    const stopPolling = () => {
      if (timer) {
        clearInterval(timer);
        timer = null;
      }
    };

    const poll = async (): Promise<void> => {
      attempts += 1;
      try {
        const fresh = await importService.getImportSession(session.id);
        if (cancelled) return;
        setSession(fresh);
        const artifacts = await importService.getImportArtifacts(session.id);
        if (cancelled) return;
        setResidualSummary(artifacts.residual_summary ?? null);

        if (POLLED_STATUSES_TERMINAL.includes(fresh.status)) {
          stopPolling();
        } else if (attempts >= MAX_POLL_ATTEMPTS) {
          stopPolling();
          setGenerateError('Timed out waiting for generation.');
        }
      } catch (error) {
        if (cancelled) return;
        stopPolling();
        setGenerateError(toMessage(error, 'Generation could not be tracked.'));
      }
    };

    importService
      .startGenerate(session.id)
      .then((started) => {
        if (!cancelled) setSession(started);
      })
      .catch((error) => {
        if (cancelled) return;
        setGenerateError(toMessage(error, 'Could not start generation.'));
      });

    void poll();
    timer = setInterval(() => {
      void poll();
    }, POLL_INTERVAL_MS);

    return () => {
      cancelled = true;
      stopPolling();
    };
  }, [step, session?.id, generateReloadToken]);

  // review_ready arrives asynchronously — hand the user straight to the diff.
  useEffect(() => {
    if (step === 'generate' && session?.status === 'review_ready') goTo('review');
  }, [step, session?.status, goTo]);

  // ── Step 4 · Review: artifact loader ──────────────────────────────────────
  useEffect(() => {
    if (step !== 'review' || !session) return undefined;

    let cancelled = false;
    setArtifactStatus('loading');
    setArtifactError(null);

    importService
      .getImportArtifacts(session.id)
      .then((payload) => {
        if (cancelled) return;
        setResidualSummary(payload.residual_summary ?? null);
        setArtifactStatus('ready');
      })
      .catch((error) => {
        if (cancelled) return;
        setArtifactError(toMessage(error, 'Could not load the residual diff.'));
        setArtifactStatus('error');
      });

    return () => {
      cancelled = true;
    };
  }, [step, session?.id, artifactReloadToken]);

  const openAdoptDialog = useCallback(() => {
    if (!session) return;
    setBranchName(suggestedBranchName(session.id));
    setAdoptDialogOpen(true);
  }, [session]);

  const handleAdopt = useCallback(async () => {
    if (!session) return;
    setAdoptDialogOpen(false);
    setAdoptBusy(true);
    setAdoptError(null);
    try {
      const result = await importService.adoptImportSession(session.id, {
        branch_name: branchName.trim() || undefined,
        guards,
      });
      setAdoptResult(result);
    } catch (error) {
      setAdoptError(toMessage(error, 'Adoption failed.'));
    } finally {
      setAdoptBusy(false);
      goTo('adopt');
    }
  }, [session, branchName, guards, goTo]);

  // ── Step 5 · Adopt: poll until the backend confirms ───────────────────────
  useEffect(() => {
    if (step !== 'adopt' || !session) return undefined;

    let cancelled = false;
    let attempts = 0;
    let timer: ReturnType<typeof setInterval> | null = null;

    const stopPolling = () => {
      if (timer) {
        clearInterval(timer);
        timer = null;
      }
    };

    const poll = async (): Promise<void> => {
      attempts += 1;
      try {
        const fresh = await importService.getImportSession(session.id);
        if (cancelled) return;
        setSession(fresh);
        if (POLLED_STATUSES_TERMINAL.includes(fresh.status)) stopPolling();
        else if (attempts >= MAX_POLL_ATTEMPTS) {
          stopPolling();
          setAdoptError('Timed out waiting for adoption.');
        }
      } catch (error) {
        if (cancelled) return;
        stopPolling();
        setAdoptError(toMessage(error, 'Could not track the adoption.'));
      }
    };

    void poll();
    timer = setInterval(() => {
      void poll();
    }, POLL_INTERVAL_MS);

    return () => {
      cancelled = true;
      stopPolling();
    };
  }, [step, session?.id]);

  const handleRestart = useCallback(() => {
    generationStartedRef.current = false;
    setStep('connect');
    setFurthestIndex(0);
    setSession(null);
    setRoleArn('');
    setExternalId('');
    setRegionsInput(DEFAULT_REGIONS_INPUT);
    setCredentialLabel('');
    setArnAttempted(false);
    setConnectBusy(false);
    setConnectError(null);
    setInventory([]);
    setInventoryStatus('idle');
    setInventoryError(null);
    setServiceFilter('all');
    setSearchTerm('');
    setSelectedIds(new Set<string>());
    setSelectionBusy(false);
    setResidualSummary(null);
    setGenerateError(null);
    setGenerateReloadToken(0);
    setArtifactStatus('idle');
    setArtifactError(null);
    setGuards({ prevent_destroy: true, ignore_changes_all: true });
    setAdoptDialogOpen(false);
    setBranchName('');
    setAdoptResult(null);
    setAdoptBusy(false);
    setAdoptError(null);
  }, []);

  const arnInvalid = !isValidRoleArn(roleArn);
  const showArnHint = arnInvalid && (roleArn.trim().length > 0 || arnAttempted);

  // ── Step bodies ───────────────────────────────────────────────────────────
  const renderConnect = (): React.ReactElement => {
    if (!currentProjectId) {
      return (
        <EmptyState
          icon={FolderOpen}
          title="Pick a project first"
          description="Pick a project first — import sessions are bound to a project"
          actionLabel="Choose a project"
          onAction={() => navigate('/dashboard')}
          className="rounded-xl border border-slate-200 bg-white"
        />
      );
    }

    return (
      <div className="space-y-5" data-testid="import-step-panel-connect">
        <div className="rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="text-sm font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">
            AssumeRole credentials
          </h2>
          <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
            Discovery assumes a read-mostly role in your AWS account. Credentials are referenced, never
            stored in the project.
          </p>
          <div className="mt-4 grid grid-cols-1 gap-4 sm:grid-cols-2">
            <Input
              id="import-role-arn"
              label="AWS role ARN"
              placeholder="arn:aws:iam::123456789012:role/import-role"
              value={roleArn}
              error={showArnHint ? INVALID_ROLE_ARN_HINT : undefined}
              onChange={(event) => setRoleArn(event.target.value)}
              className="[&_input]:min-h-[44px]"
            />
            <Input
              id="import-external-id"
              label="External ID"
              helperText="Optional — required by some cross-account trust policies."
              value={externalId}
              onChange={(event) => setExternalId(event.target.value)}
              className="[&_input]:min-h-[44px]"
            />
            <Input
              id="import-regions"
              label="Regions"
              helperText="Comma separated, e.g. us-east-1, eu-west-1"
              value={regionsInput}
              onChange={(event) => setRegionsInput(event.target.value)}
              className="[&_input]:min-h-[44px]"
            />
            <Input
              id="import-credential-label"
              label="Credential label"
              helperText="Optional — how this connection is named later."
              value={credentialLabel}
              onChange={(event) => setCredentialLabel(event.target.value)}
              className="[&_input]:min-h-[44px]"
            />
          </div>
        </div>

        {connectError && (
          <FailureNotice
            title="Connection failed"
            detail={connectError}
            testId="import-connect-error"
            onRetry={() => void handleConnect()}
          />
        )}
      </div>
    );
  };

  const renderDiscover = (): React.ReactElement => {
    if (inventoryStatus === 'loading' || inventoryStatus === 'idle') {
      return (
        <div
          className="flex flex-col items-center justify-center gap-2 rounded-xl border border-slate-200 bg-white py-16"
          data-testid="import-discover-loading"
          role="status"
        >
          <Spinner size="lg" className="text-indigo-600" aria-label="Scanning your account" />
          <div className="w-full max-w-sm px-6">
            <PollingProgress etaLabel="~30s" testId="import-discover-progress" />
          </div>
        </div>
      );
    }

    if (inventoryStatus === 'error') {
      return (
        <FailureNotice
          title="Discovery unavailable"
          detail={inventoryError ?? 'Discovery failed.'}
          testId="import-discover-error"
          onRetry={() => setInventoryReloadToken((token) => token + 1)}
        />
      );
    }

    if (inventory.length === 0) {
      return (
        <EmptyState
          icon={Radar}
          title="Nothing discovered yet"
          description="The scanner found no resources in the selected regions."
          className="rounded-xl border border-slate-200 bg-white"
        />
      );
    }

    return (
      <div className="space-y-4" data-testid="import-step-panel-discover">
        <FilterBar
          title="Inventory filters"
          hasActiveFilters={serviceFilter !== 'all' || searchTerm.trim().length > 0}
          onClear={() => {
            setServiceFilter('all');
            setSearchTerm('');
          }}
        >
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div className="[&_select]:min-h-[44px]">
              <Select
                id="import-service-filter"
                label="Service"
                value={serviceFilter}
                onChange={(event) => setServiceFilter(event.target.value)}
              >
                <option value="all">All services</option>
                {services.map((service) => (
                  <option key={service} value={service}>
                    {service}
                  </option>
                ))}
              </Select>
            </div>
            <Input
              id="import-resource-search"
              label="Filter by resource type or tag"
              placeholder="aws_instance, Name, Environment…"
              value={searchTerm}
              onChange={(event) => setSearchTerm(event.target.value)}
              className="[&_input]:min-h-[44px]"
            />
          </div>
          <p className="mt-3 text-xs text-slate-500 dark:text-slate-400">
            IAM resources are inventoried like any other service but flagged below: they rarely map
            cleanly to generated config.
          </p>
        </FilterBar>

        <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white">
          <table className="w-full border-collapse text-left text-sm" data-testid="import-inventory-table">
            <thead className="bg-gray-50 text-xs uppercase text-gray-500">
              <tr>
                <th scope="col" className="px-4 py-3 font-semibold">
                  <input
                    type="checkbox"
                    data-testid="import-select-all"
                    aria-label="Select all visible resources"
                    checked={allVisibleSelected}
                    onChange={toggleAllVisible}
                    className="h-4 w-4 rounded border-slate-300 text-indigo-600"
                  />
                </th>
                <th scope="col" className="px-4 py-3 font-semibold">Resource</th>
                <th scope="col" className="px-4 py-3 font-semibold">Cloud ID</th>
                <th scope="col" className="px-4 py-3 font-semibold">Tags</th>
                <th scope="col" className="px-4 py-3 font-semibold">Service</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {visibleItems.map((item) => {
                const tagEntries = Object.entries(item.tags);
                const shownTags = tagEntries.slice(0, 3);
                const hiddenTagCount = tagEntries.length - shownTags.length;

                return (
                  <tr key={item.id} className="align-middle hover:bg-slate-50">
                    <td className="px-4 py-3">
                      <label className="flex min-h-[44px] items-center px-1 py-2">
                        <input
                          type="checkbox"
                          data-testid={`import-row-checkbox-${item.id}`}
                          aria-label={`Include ${item.resource_type} ${item.cloud_id}`}
                          checked={selectedIds.has(item.id)}
                          onChange={() => toggleItem(item.id)}
                          className="h-4 w-4 rounded border-slate-300 text-indigo-600"
                        />
                        <span className="sr-only">Include resource</span>
                      </label>
                    </td>
                    <td className="px-4 py-3">
                      <span className="inline-flex items-center gap-2">
                        <ResourceTypeIcon item={item} />
                        <span className="font-medium text-slate-800 dark:text-slate-100">
                          {item.resource_type}
                        </span>
                      </span>
                      {item.service === 'iam' && (
                        <span
                          title="IAM resources rarely map cleanly to generated config — roles, policies and instance profiles usually need manual cleanup."
                          data-testid={`import-rough-edges-${item.id}`}
                          className="ml-2 inline-flex items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-xs font-semibold text-amber-700"
                        >
                          <AlertTriangle className="h-3.5 w-3.5 text-amber-500" aria-hidden="true" />
                          rough edges
                        </span>
                      )}
                    </td>
                    <td className="px-4 py-3 font-mono text-xs text-slate-600 dark:text-slate-400">{item.cloud_id}</td>
                    <td className="px-4 py-3">
                      <span className="flex flex-wrap items-center gap-1">
                        {shownTags.map(([tagKey, tagValue]) => (
                          <Badge key={tagKey} variant="neutral" className="normal-case">
                            {`${tagKey}=${tagValue}`}
                          </Badge>
                        ))}
                        {hiddenTagCount > 0 && (
                          <span className="text-xs font-semibold text-slate-500 dark:text-slate-400">+{hiddenTagCount}</span>
                        )}
                      </span>
                    </td>
                    <td className="px-4 py-3">
                      <Badge variant={item.service === 'iam' ? 'warning' : 'info'}>{item.service}</Badge>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>

        <p className="text-xs font-semibold text-slate-500 dark:text-slate-400" data-testid="import-selection-count">
          {`${selectedIds.size} of ${inventory.length} resources selected`}
        </p>
      </div>
    );
  };

  const renderGenerate = (): React.ReactElement => {
    const status = session?.status ?? 'pending';
    const started = status === 'generating' || status === 'review_ready' || status === 'adopted';
    const finished = status === 'review_ready' || status === 'adopted';

    const stages: StageRailProps['stages'] = [
      {
        key: 'runner',
        label: 'Connecting runner-scan container',
        state: finished || started ? 'done' : 'active',
      },
      {
        key: 'blocks',
        label: 'Generating import blocks + skeleton HCL',
        state: finished ? 'done' : started ? 'active' : 'todo',
      },
      {
        key: 'loop',
        label: 'Running tofu plan -generate-config-out loop until empty plan or residual diff',
        state: finished ? 'done' : started ? 'active' : 'todo',
        note: started && !finished ? 'Re-plans until the plan is empty or only import residue remains.' : undefined,
      },
    ];

    return (
      <div className="space-y-5" data-testid="import-step-panel-generate">
        <div className="rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="text-sm font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">Generation progress</h2>
          <div className="mt-4">
            <StageRail stages={stages} />
          </div>

          {!finished && !generateError && (
            <PollingProgress etaLabel="~1m" testId="import-generate-progress" />
          )}

          {residualSummary && (
            <div className="mt-5 flex flex-wrap items-center gap-2">
              <StatChip label="Created" value={residualSummary.create} tone="created" />
              <StatChip label="Updated" value={residualSummary.update} tone="updated" />
              <StatChip label="Residual diff" value={residualSummary.destroy} tone="residual" />
            </div>
          )}
        </div>

        {generateError && (
          <FailureNotice
            title="Generation trouble"
            detail={generateError}
            testId="import-generate-error"
            onRetry={() => {
              generationStartedRef.current = false;
              setGenerateError(null);
              setGenerateReloadToken((token) => token + 1);
            }}
            alternateLabel="Back to review"
            onAlternate={() => goTo('review')}
          />
        )}
      </div>
    );
  };

  const renderReview = (): React.ReactElement => {
    return (
      <div className="space-y-5" data-testid="import-step-panel-review">
        <section className="rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="text-sm font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">Residual diff</h2>
          <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
            Generated with guards ON — this is the difference the generator could not reconcile.
          </p>

          <div className="mt-4">
            {artifactStatus === 'loading' || artifactStatus === 'idle' ? (
              <div
                className="flex items-center justify-center py-12"
                data-testid="import-artifacts-loading"
                role="status"
              >
                <Spinner size="lg" className="text-indigo-600" aria-label="Loading the residual diff" />
              </div>
            ) : artifactStatus === 'error' ? (
              <FailureNotice
                title="Residual diff unavailable"
                detail={artifactError ?? 'Could not load the residual diff.'}
                testId="import-artifact-error"
                onRetry={() => setArtifactReloadToken((token) => token + 1)}
              />
            ) : residualRows.length > 0 ? (
              <DiffPanel resources={residualRows} />
            ) : (
              <p
                className="rounded-lg border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-600 dark:text-slate-400"
                data-testid="import-plan-converged"
              >
                Plan converged to empty — no residual differences.
              </p>
            )}
          </div>
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="flex items-center gap-2 text-sm font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">
            <ShieldCheck className="h-4 w-4 text-indigo-600" aria-hidden="true" />
            Adoption guards
          </h2>

          <div className="mt-4 space-y-4">
            {GUARD_ROWS.map((row) => (
              <div key={row.id}>
                <div className="flex items-start gap-3">
                  <input
                    id={row.id}
                    type="checkbox"
                    checked={guards[row.key]}
                    onChange={(event) =>
                      setGuards((current) => ({ ...current, [row.key]: event.target.checked }))
                    }
                    className="mt-1 h-4 w-4 shrink-0 rounded border-slate-300 text-indigo-600"
                  />
                  <label
                    htmlFor={row.id}
                    className="flex min-h-[44px] cursor-pointer items-center text-sm font-semibold text-slate-800 dark:text-slate-100"
                  >
                    {row.label}
                  </label>
                </div>
                <p className="mt-1 pl-7 text-xs text-slate-500 dark:text-slate-400">{row.description}</p>
              </div>
            ))}
          </div>

          <p className="mt-4 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-xs font-medium text-amber-800">
            Imports are never auto-applied. Adoption commits to a migration branch — not main — and
            registers a drift baseline.
          </p>
        </section>
      </div>
    );
  };

  const renderAdopt = (): React.ReactElement => {
    const status = session?.status;

    if (adoptError) {
      return (
        <FailureNotice
          title="Adoption incomplete"
          detail={adoptError}
          testId="import-adopt-error"
          onRetry={() => void handleAdopt()}
          alternateLabel="Back to review"
          onAlternate={() => goTo('review')}
        />
      );
    }

    if (status === 'failed') {
      return (
        <FailureNotice
          title="Adoption failed"
          detail={session?.error ?? 'The backend reported a failure during adoption.'}
          testId="import-adopt-session-error"
          onRetry={() => void handleAdopt()}
          retryLabel="Try again"
          alternateLabel="Back to review"
          onAlternate={() => goTo('review')}
        />
      );
    }

    if (status === 'adopted') {
      const importedCount = Math.max(selectedIds.size, inventory.length);
      return (
        <div className="rounded-xl border border-emerald-200 bg-white p-6 text-center" data-testid="import-adopt-success">
          {/* Celebration: spring scale-in checkmark, stroke drawn via pathLength. */}
          <motion.svg
            viewBox="0 0 52 52"
            className="mx-auto h-16 w-16"
            role="img"
            aria-label="Adoption succeeded"
            initial={{ scale: 0.4, opacity: 0 }}
            animate={{ scale: 1, opacity: 1 }}
            transition={{ type: 'spring', stiffness: 260, damping: 18 }}
          >
            <motion.circle
              cx="26"
              cy="26"
              r="24"
              fill="none"
              stroke="#059669"
              strokeWidth="3"
              initial={{ pathLength: 0 }}
              animate={{ pathLength: 1 }}
              transition={{ duration: 0.6, ease: 'easeOut' }}
            />
            <motion.path
              d="M15 27l7.5 7.5L37 20"
              fill="none"
              stroke="#059669"
              strokeWidth="4"
              strokeLinecap="round"
              strokeLinejoin="round"
              initial={{ pathLength: 0 }}
              animate={{ pathLength: 1 }}
              transition={{ delay: 0.55, duration: 0.35, ease: 'easeOut' }}
            />
          </motion.svg>

          <motion.h2
            className="mt-4 text-xl font-black text-slate-900 dark:text-slate-50"
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay: 0.75, duration: 0.4 }}
          >
            Infrastructure adopted successfully!
          </motion.h2>
          <motion.p
            className="mx-auto mt-2 max-w-xl text-sm text-slate-600 dark:text-slate-400"
            data-testid="import-adopt-success-subtext"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            transition={{ delay: 0.95, duration: 0.4 }}
          >
            {`${importedCount} resource${importedCount === 1 ? '' : 's'} imported into ${
              adoptResult?.branch ?? 'the migration branch'
            }${adoptResult ? ` — state baselined at v${adoptResult.state_version_after}` : ''}.`}
          </motion.p>
          <dl className="mx-auto mt-5 max-w-xl space-y-3 text-left">
            <div>
              <dt className="text-xs font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">Migration branch</dt>
              <dd className="mt-1 font-mono text-xs text-slate-800 dark:text-slate-100">
                {adoptResult ? `${adoptResult.repo_ref} @ ${adoptResult.branch}` : '—'}
              </dd>
            </div>
            <div>
              <dt className="text-xs font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">State versions</dt>
              <dd className="mt-1 text-sm text-slate-800 dark:text-slate-100">
                {adoptResult
                  ? `v${adoptResult.state_version_before} -> v${adoptResult.state_version_after}`
                  : '—'}
              </dd>
            </div>
            <div>
              <dt className="text-xs font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">Guards</dt>
              <dd className="mt-1 text-sm text-slate-800 dark:text-slate-100">
                prevent_destroy + ignore_changes active — relax them after the first clean plan.
              </dd>
            </div>
          </dl>

          <div
            className="mt-6 flex flex-wrap items-center justify-center gap-3"
            data-testid="import-adopt-next-actions"
          >
            <Button
              className="min-h-[44px]"
              data-testid="import-open-workspace"
              onClick={() => navigate('/workspace-manager')}
            >
              Open in Workspace
            </Button>
            <Button
              variant="secondary"
              className="min-h-[44px]"
              data-testid="import-deploy-now"
              onClick={() => navigate('/deployments')}
            >
              Deploy Now
            </Button>
            <Button
              variant="secondary"
              className="min-h-[44px]"
              data-testid="import-connect-git-repo"
              onClick={() => navigate('/settings')}
            >
              Connect Git Repo
            </Button>
          </div>

          <Button variant="secondary" className="mt-6 min-h-[44px]" onClick={handleRestart}>
            Start another import
          </Button>
        </div>
      );
    }

    return (
      <div
        className="flex flex-col items-center justify-center gap-3 rounded-xl border border-slate-200 bg-white py-16"
        data-testid="import-adopt-progress"
        role="status"
      >
        <Spinner size="lg" className="text-indigo-600" aria-label="Adopting" />
        <p className="text-sm text-slate-600 dark:text-slate-400">Creating Gitea migration branch and importing state…</p>
      </div>
    );
  };

  // ── Footer action per step ────────────────────────────────────────────────
  const renderPrimaryAction = (): React.ReactNode => {
    switch (step) {
      case 'connect':
        return (
          <Button
            data-testid="import-primary-action"
            className="min-h-[44px]"
            disabled={!currentProjectId}
            isLoading={connectBusy}
            onClick={() => void handleConnect()}
          >
            Connect &amp; discover
          </Button>
        );
      case 'discover':
        return (
          <Button
            data-testid="import-primary-action"
            className="min-h-[44px]"
            disabled={inventoryStatus !== 'ready' || selectedIds.size === 0}
            isLoading={selectionBusy}
            onClick={() => void handleDiscoverContinue()}
          >
            Continue
          </Button>
        );
      case 'generate':
        return (
          <Button
            data-testid="import-primary-action"
            className="min-h-[44px]"
            variant="secondary"
            disabled={session?.status !== 'review_ready'}
            onClick={() => goTo('review')}
          >
            Review the diff
          </Button>
        );
      case 'review':
        return (
          <Button
            data-testid="import-primary-action"
            className="min-h-[44px]"
            disabled={artifactStatus === 'loading' || artifactStatus === 'idle'}
            onClick={openAdoptDialog}
          >
            Review &amp; adopt…
          </Button>
        );
      case 'adopt':
        return null;
      default:
        return null;
    }
  };

  return (
    <div className="mx-auto w-full max-w-6xl px-4 py-6 sm:px-6" data-testid="import-wizard-page">
      <header className="mb-5">
        <h1 className="text-xl font-black text-slate-900 dark:text-slate-50">
          Import existing infrastructure
        </h1>
        <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
          Brownfield migration: discover live AWS resources, generate config, review the residual
          diff, then adopt.
        </p>
      </header>

      {/* Sticky on lg+ so long forms keep the stepper visible; inline on mobile. */}
      <div className="-mx-4 px-4 sm:-mx-6 sm:px-6 lg:sticky lg:top-0 lg:z-20 lg:border-b lg:border-slate-200 lg:bg-white/95 lg:py-3 lg:backdrop-blur-sm lg:dark:border-slate-700 lg:dark:bg-slate-900/95">
        <StepRail
          currentStep={step}
          furthestIndex={furthestIndex}
          onSelect={(next) => setStep(next)}
        />
      </div>

      <main className="mt-6">
        {step === 'connect' && renderConnect()}
        {step === 'discover' && renderDiscover()}
        {step === 'generate' && renderGenerate()}
        {step === 'review' && renderReview()}
        {step === 'adopt' && renderAdopt()}
      </main>

      <div
        className="sticky bottom-0 z-10 mt-8 flex items-center justify-between gap-3 border-t border-slate-200 bg-white/95 px-1 py-3 backdrop-blur"
        data-testid="import-footer"
      >
        <Button
          variant="secondary"
          className="min-h-[44px]"
          disabled={stepIndex === 0}
          onClick={() => {
            const previous = STEP_ORDER[Math.max(0, stepIndex - 1)];
            setStep(previous);
          }}
        >
          Back
        </Button>
        {renderPrimaryAction()}
      </div>

      <Modal
        isOpen={adoptDialogOpen}
        onClose={() => setAdoptDialogOpen(false)}
        title="Adopt imported infrastructure"
        subtitle={session ? `Session ${truncateId(session.id)}` : undefined}
        size="lg"
        data-testid="import-adopt-dialog"
      >
        <div className="space-y-4">
          <Input
            id="import-branch-name"
            label="Migration branch name"
            helperText="Adoption pushes here — main is never touched."
            value={branchName}
            onChange={(event) => setBranchName(event.target.value)}
            className="[&_input]:min-h-[44px]"
          />

          <ul className="space-y-1 rounded-lg border border-slate-200 bg-slate-50 p-4 text-xs text-slate-600 dark:text-slate-400">
            <li>prevent_destroy: {guards.prevent_destroy ? 'on' : 'off'}</li>
            <li>ignore_changes = all: {guards.ignore_changes_all ? 'on' : 'off'}</li>
            <li>Regions scanned: {Math.max(parseRegions(regionsInput).length, 1)}</li>
            <li>Resources selected: {selectedIds.size}</li>
          </ul>

          <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs font-medium text-amber-800">
            Nothing is applied. Adoption writes a migration branch, imports state and records a drift
            baseline.
          </p>

          <div className="flex flex-wrap items-center justify-end gap-2">
            <Button
              variant="secondary"
              className="min-h-[44px]"
              onClick={() => setAdoptDialogOpen(false)}
            >
              Cancel
            </Button>
            <Button
              variant="danger"
              className="min-h-[44px]"
              data-testid="import-confirm-adopt"
              isLoading={adoptBusy}
              onClick={() => void handleAdopt()}
            >
              Adopt now
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
};

export default ImportWizardPage;
