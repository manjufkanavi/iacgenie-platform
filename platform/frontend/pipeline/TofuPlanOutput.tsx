// SPDX-License-Identifier: MPL-2.0
import React, { useState, useEffect, useRef, useMemo } from 'react';
import Card from '../ui/Card';
import {
  Search,
  Download,
  Copy,
  Check,
  ChevronDown,
  ChevronUp,
  ChevronRight,
  Plus,
  Minus,
  Pencil,
  Eye,
  Equal,
  Boxes,
  Braces,
  Table2,
  ShieldCheck,
  Undo2,
  Lock,
} from 'lucide-react';
import toast from 'react-hot-toast';
import type {
  PlanAttributeDiff,
  PlanCategory,
  PlanDocument,
  PlanResource,
  PlanResourceSummary,
} from '../services/tofuPlanService';

interface TofuPlanOutputProps {
  /** Raw console text (legacy text mode). Ignored when `planData` is supplied. */
  output: string;
  mode?: 'plan' | 'apply' | 'output';
  isLive?: boolean;
  maxLines?: number;
  searchQuery?: string;
  onResourceClick?: (address: string) => void;
  className?: string;
  // --- VFY-2.3: structured real-plan rendering -----------------------------
  /** When present, render the reviewable resource table instead of raw text. */
  planData?: PlanDocument | null;
  /** Approval metadata for the banner (sha256 binding + approved flag). */
  planMeta?: {
    planSha256?: string | null;
    approved?: boolean;
    approvedAt?: string | null;
    approvedBy?: string | null;
    comment?: string | null;
  } | null;
  /** Present -> render an Approve action in the banner (parent owns confirm+API). */
  onApprove?: () => void;
  /** Present -> render a Revoke action in the banner. */
  onRevoke?: () => void;
  /** Disable Approve/Revoke while a mutation is in flight. */
  approvalPending?: boolean;
}

const RESOURCE_REGEX = /\b((?:aws|google|azurerm|kubernetes|docker|null|random)_[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+)\b/g;

// ---------------------------------------------------------------------------
// VFY-2.3 — structured plan view
// ---------------------------------------------------------------------------

interface CategoryMeta {
  label: string;
  icon: React.ComponentType<{ size?: number | string; className?: string }>;
  textClass: string;
  bgClass: string;
  ringClass: string;
}

const CATEGORY_ORDER: PlanCategory[] = ['add', 'change', 'destroy', 'noop', 'read', 'other'];

const CATEGORY_META: Record<PlanCategory, CategoryMeta> = {
  add: {
    label: 'Add',
    icon: Plus,
    textClass: 'text-[var(--color-plan-create)]',
    bgClass: 'bg-[var(--color-impact-create-bg)]',
    ringClass: 'ring-[var(--color-impact-create-text)]/30',
  },
  change: {
    label: 'Change',
    icon: Pencil,
    textClass: 'text-[var(--color-plan-update)]',
    bgClass: 'bg-[var(--color-impact-update-bg)]',
    ringClass: 'ring-[var(--color-impact-update-text)]/30',
  },
  destroy: {
    label: 'Destroy',
    icon: Minus,
    textClass: 'text-[var(--color-plan-destroy)]',
    bgClass: 'bg-[var(--color-impact-destroy-bg)]',
    ringClass: 'ring-[var(--color-impact-destroy-text)]/30',
  },
  noop: {
    label: 'No-op',
    icon: Equal,
    textClass: 'text-slate-500 dark:text-slate-400',
    bgClass: 'bg-slate-100 dark:bg-slate-800/60',
    ringClass: 'ring-slate-400/30',
  },
  read: {
    label: 'Read',
    icon: Eye,
    textClass: 'text-[var(--color-status-info)]',
    bgClass: 'bg-[var(--color-status-info-bg)]',
    ringClass: 'ring-[var(--color-status-info-text)]/30',
  },
  other: {
    label: 'Other',
    icon: Boxes,
    textClass: 'text-slate-500 dark:text-slate-400',
    bgClass: 'bg-slate-100 dark:bg-slate-800/60',
    ringClass: 'ring-slate-400/30',
  },
};

const shortHash = (hash?: string | null): string =>
  hash && hash.length >= 12 ? `${hash.slice(0, 12)}…` : hash || '';

const formatTime = (iso?: string | null): string => {
  if (!iso) return '';
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
};

interface SummaryChipProps {
  label: string;
  count: number;
  meta: CategoryMeta;
}

const SummaryChip: React.FC<SummaryChipProps> = ({ label, count, meta }) => {
  const Icon = meta.icon;
  return (
    <div
      className={`flex items-center gap-2 px-3 py-2 rounded-lg ring-1 ${meta.bgClass} ${meta.ringClass}`}
      title={`${count} ${label}`}
    >
      <Icon size={14} className={meta.textClass} />
      <span className={`text-lg font-black tabular-nums leading-none ${meta.textClass}`}>{count}</span>
      <span className="text-[10px] font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
        {label}
      </span>
    </div>
  );
};

// ---------------------------------------------------------------------------
// ROUND-2 hardening — bucket-proof readers for recorded plan documents.
//
// `GET /api/tofu/<sid>/plan` rows are persisted verbatim from `tofu show -json`:
// a resource can legitimately carry `attributes: {}` (no diff worth reporting),
// a half-populated diff (`{ added: [...] }` only), a non-array `actions`, or no
// `resource_summary` at all. A `?? {}` fallback only rescues the NULLISH case —
// a truthy-but-partial object sails straight through and the first
// `.length` read on a missing bucket detonates the render.
// ---------------------------------------------------------------------------

const EMPTY_ATTRIBUTE_LIST: string[] = [];
const EMPTY_UPDATED_ROWS: Array<Record<string, unknown>> = [];
const EMPTY_RESOURCE_ROWS: PlanResource[] = [];

const finiteNumber = (value: unknown, fallback = 0): number =>
  typeof value === 'number' && Number.isFinite(value) ? value : fallback;

const toStringArray = (value: unknown): string[] =>
  Array.isArray(value) ? (value as string[]).filter((entry) => typeof entry === 'string') : EMPTY_ATTRIBUTE_LIST;

const toUpdateRows = (value: unknown): Array<Record<string, unknown>> =>
  Array.isArray(value)
    ? (value as unknown[]).filter(
        (row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object'
      )
    : EMPTY_UPDATED_ROWS;

/** Every attribute bucket normalised independently — never trust the container alone. */
const readAttributes = (resource?: PlanResource | null): PlanAttributeDiff => {
  const raw =
    resource && typeof resource.attributes === 'object' && resource.attributes !== null
      ? (resource.attributes as Partial<PlanAttributeDiff>)
      : {};
  return {
    added: toStringArray(raw.added),
    removed: toStringArray(raw.removed),
    updated: toUpdateRows(raw.updated).map((row) => ({
      attribute: typeof row.attribute === 'string' ? row.attribute : '',
      before: typeof row.before === 'string' ? row.before : null,
      after: typeof row.after === 'string' ? row.after : null,
    })),
    unchanged: finiteNumber(raw.unchanged),
  };
};

const readActions = (resource?: PlanResource | null): string[] =>
  Array.isArray(resource?.actions) ? (resource?.actions as string[]) : EMPTY_ATTRIBUTE_LIST;

const readSummary = (value: unknown): PlanResourceSummary => {
  const raw = value && typeof value === 'object' ? (value as Record<string, unknown>) : {};
  return {
    add: finiteNumber(raw.add),
    change: finiteNumber(raw.change),
    destroy: finiteNumber(raw.destroy),
    no_op: finiteNumber(raw.no_op),
    read: finiteNumber(raw.read),
    total: finiteNumber(raw.total),
  };
};

interface AttributeDiffListProps {
  resource: PlanResource;
}

/** Collapsed-by-parent per-resource attribute diff (added / removed / updated). */
const AttributeDiffList: React.FC<AttributeDiffListProps> = ({ resource }) => {
  // ROUND-2 CRASH SITE #2 — `resource.attributes ?? {...}` only rescued the NULLISH
  // shape. Rows persisted as `attributes: {}` (or with a single bucket filled) are
  // TRUTHY, so the fallback never engaged and `attributes.added.length` threw
  //     TypeError: Cannot read properties of undefined (reading 'length')
  // the moment an operator expanded the row. Normalise each bucket instead.
  const attributes: PlanAttributeDiff = readAttributes(resource);
  const hasAny =
    attributes.added.length > 0 ||
    attributes.removed.length > 0 ||
    attributes.updated.length > 0;

  if (!hasAny) {
    return (
      <p className="text-[11px] font-mono text-slate-500 dark:text-slate-400 italic">
        No attribute-level differences reported
        {attributes.unchanged > 0 ? ` (${attributes.unchanged} unchanged)` : ''}.
      </p>
    );
  }

  return (
    <div className="space-y-2">
      {attributes.added.length > 0 && (
        <div>
          <p className="text-[10px] font-bold uppercase tracking-wider text-[var(--color-plan-create)] mb-1">
            Added ({attributes.added.length})
          </p>
          <div className="flex flex-wrap gap-1">
            {attributes.added.map((path) => (
              <code
                key={`add-${path}`}
                className="px-1.5 py-0.5 rounded bg-[var(--color-impact-create-bg)] text-[var(--color-plan-create)] text-[10px] font-mono"
              >
                + {path}
              </code>
            ))}
          </div>
        </div>
      )}

      {attributes.removed.length > 0 && (
        <div>
          <p className="text-[10px] font-bold uppercase tracking-wider text-[var(--color-plan-destroy)] mb-1">
            Removed ({attributes.removed.length})
          </p>
          <div className="flex flex-wrap gap-1">
            {attributes.removed.map((path) => (
              <code
                key={`rm-${path}`}
                className="px-1.5 py-0.5 rounded bg-[var(--color-impact-destroy-bg)] text-[var(--color-plan-destroy)] text-[10px] font-mono"
              >
                − {path}
              </code>
            ))}
          </div>
        </div>
      )}

      {attributes.updated.length > 0 && (
        <div>
          <p className="text-[10px] font-bold uppercase tracking-wider text-[var(--color-plan-update)] mb-1">
            Updated ({attributes.updated.length})
          </p>
          <ul className="space-y-1">
            {attributes.updated.map((row) => (
              <li key={`upd-${row.attribute}`} className="text-[11px] font-mono leading-relaxed">
                <span className="text-slate-600 dark:text-slate-300">{row.attribute}</span>{' '}
                <span className="text-[var(--color-plan-destroy)] line-through decoration-1">
                  {row.before ?? '∅'}
                </span>{' '}
                <span className="text-slate-400">→</span>{' '}
                <span className="text-[var(--color-plan-create)]">{row.after ?? '∅'}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {attributes.unchanged > 0 && (
        <p className="text-[10px] font-mono text-slate-400 dark:text-slate-500">
          {attributes.unchanged} unchanged attribute(s)
        </p>
      )}
    </div>
  );
};

interface ResourceRowProps {
  resource: PlanResource;
  expanded: boolean;
  onToggle: () => void;
  onSelect?: (address: string) => void;
}

const ResourceRow: React.FC<ResourceRowProps> = ({ resource, expanded, onToggle, onSelect }) => {
  const meta = CATEGORY_META[resource.category] ?? CATEGORY_META.other;
  const Icon = meta.icon;
  const attributes = readAttributes(resource);
  const actions = readActions(resource);
  const attrCount = attributes.added.length + attributes.removed.length + attributes.updated.length;

  return (
    <div className="border border-slate-200 dark:border-slate-800 rounded-lg overflow-hidden">
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={expanded}
        className="w-full flex items-center gap-2 px-3 py-2 text-left hover:bg-slate-50 dark:hover:bg-slate-800/40 transition-colors"
      >
        {expanded ? (
          <ChevronDown size={14} className="text-slate-400 shrink-0" />
        ) : (
          <ChevronRight size={14} className="text-slate-400 shrink-0" />
        )}
        <span className={`flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-bold uppercase ${meta.bgClass} ${meta.textClass} shrink-0`}>
          <Icon size={11} />
          {meta.label}
        </span>
        <code
          className="flex-1 min-w-0 truncate text-xs font-mono font-semibold text-slate-800 dark:text-slate-200 hover:text-[var(--color-brand-primary)] cursor-pointer"
          title={resource.address}
          onClick={(event) => {
            event.stopPropagation();
            onSelect?.(resource.address);
          }}
        >
          {resource.address}
        </code>
        {actions.length > 0 && (
          <span className="hidden sm:inline text-[10px] font-mono text-slate-400 shrink-0">
            [{actions.join(',')}]
          </span>
        )}
        {attrCount > 0 && (
          <span className="text-[10px] font-bold text-slate-500 dark:text-slate-400 shrink-0">
            {attrCount} attr{attrCount === 1 ? '' : 's'}
          </span>
        )}
      </button>

      {expanded && (
        <div className="px-3 pb-3 pt-1 border-t border-slate-100 dark:border-slate-800/60 bg-slate-50/40 dark:bg-slate-900/30">
          {(resource.type || resource.provider_name) && (
            <p className="text-[10px] font-mono text-slate-400 dark:text-slate-500 mb-2">
              {resource.type && <>type: {resource.type}</>}
              {resource.provider_name && <> · provider: {resource.provider_name}</>}
              {resource.mode && resource.mode !== 'managed' && <> · mode: {resource.mode}</>}
            </p>
          )}
          <AttributeDiffList resource={resource} />
        </div>
      )}
    </div>
  );
};

interface TofuStructuredPlanProps {
  plan: PlanDocument;
  meta?: TofuPlanOutputProps['planMeta'];
  onApprove?: () => void;
  onRevoke?: () => void;
  approvalPending?: boolean;
  onResourceClick?: (address: string) => void;
}

/** Reviewable resource table: summary chips, grouped diffs, raw-JSON toggle, gate banner. */
const TofuStructuredPlan: React.FC<TofuStructuredPlanProps> = ({
  plan,
  meta,
  onApprove,
  onRevoke,
  approvalPending = false,
  onResourceClick,
}) => {
  const [view, setView] = useState<'table' | 'json'>('table');
  const [collapsedGroups, setCollapsedGroups] = useState<Set<PlanCategory>>(new Set());
  const [expandedResources, setExpandedResources] = useState<Set<string>>(new Set());

  // Defensive: `GET /api/tofu/<sid>/plan` answers 200 with a plan whose resource list,
  // summary or individual rows can be absent/half-built (HUMAN_REVIEW session parked
  // before the plan finished recording, destroyed session replayed from archive).
  // Stable identities matter too: the empty fallbacks are module constants so the
  // grouping memo does not rebuild on every keystroke.
  const safePlan: PlanDocument =
    plan && typeof plan === 'object' ? plan : ({} as PlanDocument);
  const resources: PlanResource[] = Array.isArray(safePlan.resources)
    ? safePlan.resources.filter((row): row is PlanResource => Boolean(row) && typeof row === 'object')
    : EMPTY_RESOURCE_ROWS;
  const summary: PlanResourceSummary = readSummary(safePlan.resource_summary);
  const groups = useMemo(() => {
    const map = new Map<PlanCategory, PlanResource[]>();
    for (const category of CATEGORY_ORDER) map.set(category, []);
    for (const resource of resources) {
      const bucket = map.get(resource.category) ?? map.get('other')!;
      bucket.push(resource);
    }
    return map;
  }, [resources]);

  const activeCategories = CATEGORY_ORDER.filter((category) => (groups.get(category)?.length ?? 0) > 0);

  const toggleGroup = (category: PlanCategory) => {
    setCollapsedGroups((previous) => {
      const next = new Set(previous);
      if (next.has(category)) next.delete(category);
      else next.add(category);
      return next;
    });
  };

  const toggleResource = (address: string) => {
    setExpandedResources((previous) => {
      const next = new Set(previous);
      if (next.has(address)) next.delete(address);
      else next.add(address);
      return next;
    });
  };

  const approved = meta?.approved === true;

  return (
    <div className="flex flex-col">
      {/* Approval / gate banner */}
      {(onApprove || onRevoke || meta) && (
        <div
          className={`flex flex-wrap items-center gap-3 px-4 py-2.5 border-b ${
            approved
              ? 'bg-[var(--color-impact-create-bg)] border-[var(--color-impact-create-text)]/30'
              : 'bg-[var(--color-permission-banner-bg)] border-[var(--color-severity-warning)]/30'
          }`}
        >
          {approved ? (
            <ShieldCheck size={16} className="text-[var(--color-plan-create)] shrink-0" />
          ) : (
            <Lock size={16} className="text-[var(--color-severity-warning)] shrink-0" />
          )}
          <div className="flex-1 min-w-0">
            <p
              className={`text-xs font-bold ${
                approved
                  ? 'text-[var(--color-plan-create)]'
                  : 'text-[var(--color-permission-banner-text)]'
              }`}
            >
              {approved ? 'Plan approved — apply unlocked' : 'Awaiting approval — apply is locked'}
            </p>
            {meta?.planSha256 && (
              <p className="text-[10px] font-mono text-slate-500 dark:text-slate-400 truncate">
                sha256: {shortHash(meta.planSha256)}
                {meta.approvedAt ? ` · ${formatTime(meta.approvedAt)}` : ''}
                {meta.approvedBy ? ` · by ${meta.approvedBy}` : ''}
                {meta.comment ? ` · “${meta.comment}”` : ''}
              </p>
            )}
          </div>
          {!approved && onApprove && (
            <button
              type="button"
              onClick={onApprove}
              disabled={approvalPending}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-bold rounded-md bg-[var(--color-brand-primary)] text-white hover:bg-[var(--color-brand-primary-hover)] disabled:opacity-50 disabled:cursor-not-allowed active:scale-95 transition-all shrink-0"
            >
              <ShieldCheck size={13} />
              {approvalPending ? 'Approving…' : 'Approve plan'}
            </button>
          )}
          {approved && onRevoke && (
            <button
              type="button"
              onClick={onRevoke}
              disabled={approvalPending}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-bold rounded-md border border-slate-300 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 disabled:cursor-not-allowed active:scale-95 transition-all shrink-0"
            >
              <Undo2 size={13} />
              {approvalPending ? 'Working…' : 'Revoke'}
            </button>
          )}
        </div>
      )}

      {/* Toolbar: view toggle + meta */}
      <div className="flex flex-wrap items-center gap-2 px-4 py-2.5 border-b border-slate-200 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-900/40">
        <div className="flex items-center gap-1 mr-auto">
          <button
            type="button"
            onClick={() => setView('table')}
            className={`flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-bold rounded-md transition ${
              view === 'table'
                ? 'bg-[var(--color-brand-primary)] text-white'
                : 'text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            <Table2 size={13} /> Resources
          </button>
          <button
            type="button"
            onClick={() => setView('json')}
            className={`flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-bold rounded-md transition ${
              view === 'json'
                ? 'bg-[var(--color-brand-primary)] text-white'
                : 'text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            <Braces size={13} /> Raw JSON
          </button>
        </div>
        {safePlan.terraform_version && (
          <span className="text-[10px] font-mono text-slate-400 dark:text-slate-500">
            tofu {safePlan.terraform_version}
          </span>
        )}
        {safePlan.timestamp && (
          <span className="text-[10px] font-mono text-slate-400 dark:text-slate-500">
            {formatTime(safePlan.timestamp)}
          </span>
        )}
      </div>

      {view === 'json' ? (
        <pre className="overflow-auto p-4 font-mono text-[11px] leading-relaxed text-slate-700 dark:text-slate-300 bg-[var(--color-tofu-bg)] max-h-[520px] select-text">
          <code>{JSON.stringify(safePlan, null, 2)}</code>
        </pre>
      ) : (
        <div className="p-4 space-y-4">
          {/* Summary chips */}
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2">
            <SummaryChip label="Add" count={summary.add} meta={CATEGORY_META.add} />
            <SummaryChip label="Change" count={summary.change} meta={CATEGORY_META.change} />
            <SummaryChip label="Destroy" count={summary.destroy} meta={CATEGORY_META.destroy} />
            <SummaryChip label="No-op" count={summary.no_op} meta={CATEGORY_META.noop} />
            <SummaryChip label="Read" count={summary.read} meta={CATEGORY_META.read} />
          </div>

          {safePlan.resources_truncated && (
            <p className="text-[11px] font-mono text-[var(--color-severity-warning)]">
              Showing the first {resources.length} resources — the full plan contains more.
            </p>
          )}

          {resources.length === 0 ? (
            <div className="flex items-center justify-center h-32 text-sm italic text-slate-500 dark:text-slate-400">
              No resource changes — the configuration matches the current state.
            </div>
          ) : (
            <div className="space-y-3">
              {activeCategories.map((category) => {
                const items = groups.get(category) ?? [];
                const metaCat = CATEGORY_META[category];
                const collapsed = collapsedGroups.has(category);
                const CatIcon = metaCat.icon;
                return (
                  <div key={category}>
                    <button
                      type="button"
                      onClick={() => toggleGroup(category)}
                      aria-expanded={!collapsed}
                      className="w-full flex items-center gap-2 mb-1.5 group"
                    >
                      {collapsed ? (
                        <ChevronRight size={14} className="text-slate-400" />
                      ) : (
                        <ChevronDown size={14} className="text-slate-400" />
                      )}
                      <CatIcon size={13} className={metaCat.textClass} />
                      <span className={`text-xs font-bold uppercase tracking-wider ${metaCat.textClass}`}>
                        {metaCat.label}
                      </span>
                      <span className="text-[10px] font-bold text-slate-500 dark:text-slate-400">
                        ({items.length})
                      </span>
                      <span className="flex-1 border-t border-slate-200 dark:border-slate-800 ml-1" />
                    </button>
                    {!collapsed && (
                      <div className="space-y-1.5 pl-1">
                        {items.map((resource, rowIndex) => {
                          // Archived/truncated rows can lose their address — keep a
                          // stable key + toggle target regardless.
                          const rowAddress =
                            typeof resource.address === 'string' && resource.address
                              ? resource.address
                              : `${category}#${rowIndex}`;
                          return (
                            <ResourceRow
                              key={rowAddress}
                              resource={resource}
                              expanded={expandedResources.has(rowAddress)}
                              onToggle={() => toggleResource(rowAddress)}
                              onSelect={onResourceClick}
                            />
                          );
                        })}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}
    </div>
  );
};

// ---------------------------------------------------------------------------
// Legacy raw-text console (preserved for PipelineDetailView + apply/output modes)
// ---------------------------------------------------------------------------

export const TofuPlanOutput: React.FC<TofuPlanOutputProps> = ({
  output,
  mode = 'plan',
  isLive = false,
  maxLines = 200,
  searchQuery: propSearchQuery = '',
  onResourceClick,
  className = '',
  planData = null,
  planMeta = null,
  onApprove,
  onRevoke,
  approvalPending = false,
}) => {
  const [searchQuery, setSearchQuery] = useState(propSearchQuery);
  const [showAll, setShowAll] = useState(false);
  const [copied, setCopied] = useState(false);

  const containerRef = useRef<HTMLDivElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setSearchQuery(propSearchQuery);
  }, [propSearchQuery]);

  // Structured real-plan mode short-circuits the raw-text console entirely.
  const structured = planData !== null && planData !== undefined;

  // Split into lines
  const allLines = useMemo(() => {
    if (!output) return [];
    return output.split('\n');
  }, [output]);

  // Filter lines by search query if present
  const filteredLines = useMemo(() => {
    if (!searchQuery) return allLines.map((line, idx) => ({ line, originalIndex: idx }));

    const query = searchQuery.toLowerCase();
    return allLines
      .map((line, idx) => ({ line, originalIndex: idx }))
      .filter(({ line }) => line.toLowerCase().includes(query));
  }, [allLines, searchQuery]);

  // Slice lines based on maxLines and collapse state
  const visibleLines = useMemo(() => {
    if (showAll || searchQuery) return filteredLines;
    return filteredLines.slice(0, maxLines);
  }, [filteredLines, showAll, maxLines, searchQuery]);

  // Auto-scroll when live content changes
  useEffect(() => {
    if (isLive && bottomRef.current) {
      bottomRef.current.scrollIntoView({ behavior: 'smooth' });
    }
  }, [allLines.length, isLive]);

  const handleCopy = () => {
    const text = structured && planData ? JSON.stringify(planData, null, 2) : output;
    navigator.clipboard.writeText(text);
    setCopied(true);
    toast.success('Plan output copied to clipboard');
    setTimeout(() => setCopied(false), 2000);
  };

  const handleExport = () => {
    const text = structured && planData ? JSON.stringify(planData, null, 2) : output;
    const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `tofu-${mode}-output-${new Date().toISOString().slice(0, 10)}.log`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
    toast.success('Logs exported successfully');
  };

  // Helper to parse line highlighting styles
  const getLineStyle = (line: string): { className: string; style?: React.CSSProperties } => {
    if (mode === 'plan') {
      if (/^\s*\+/.test(line)) return { className: 'text-[var(--color-plan-create)]' };
      if (/^\s*~/.test(line)) return { className: 'text-[var(--color-plan-update)]' };
      if (/^\s*-/.test(line)) return { className: 'text-[var(--color-plan-destroy)]' };
      if (/^\s*#/.test(line)) return { className: 'text-[var(--color-tofu-comment)]' };
      if (/Warning:/.test(line)) return { className: 'text-[var(--color-severity-warning)]' };
      if (/Error:/.test(line)) return { className: 'text-[var(--color-severity-error)] font-bold' };
      if (/#\s+\w+/.test(line)) return { className: 'text-[var(--color-plan-resource)]' };
    }

    if (mode === 'apply') {
      if (/#.*will be created/.test(line)) return { className: 'text-[var(--color-plan-create)]' };
      if (/#.*will be updated/.test(line)) return { className: 'text-[var(--color-plan-update)]' };
      if (/#.*will be destroyed/.test(line)) return { className: 'text-[var(--color-plan-destroy)]' };
      if (/Error:/.test(line)) return { className: 'text-[var(--color-severity-error)] font-bold' };
      if (/Warning:/.test(line)) return { className: 'text-[var(--color-severity-warning)]' };
      if (/^\*/.test(line)) return { className: 'text-[var(--color-text-secondary)]' };
      if (/Apply complete!/.test(line)) return { className: 'text-[var(--color-plan-create)] font-bold' };
    }

    return { className: 'text-[var(--color-tofu-text)]' };
  };

  // Render text segment, highlighting search query and making resources clickable
  const renderLineContent = (lineText: string) => {
    // If output mode and matches key = value pattern
    if (mode === 'output') {
      const match = lineText.match(/^(\s*[\w.-]+)\s*=\s*(.*)$/);
      if (match) {
        const [, key, val] = match;
        return (
          <>
            <span className="text-[var(--color-tofu-key)] font-semibold">{key}</span>
            <span className="text-[var(--color-tofu-text)]"> = </span>
            <span className="text-[var(--color-tofu-value)]">{val}</span>
          </>
        );
      }
    }

    // Identify and split by resource addresses to make them clickable
    let parts: { text: string; isResource: boolean }[] = [];
    let lastIndex = 0;
    let match;

    RESOURCE_REGEX.lastIndex = 0;
    while ((match = RESOURCE_REGEX.exec(lineText)) !== null) {
      const matchStr = match[0];
      const matchIndex = match.index;

      if (matchIndex > lastIndex) {
        parts.push({ text: lineText.substring(lastIndex, matchIndex), isResource: false });
      }
      parts.push({ text: matchStr, isResource: true });
      lastIndex = RESOURCE_REGEX.lastIndex;
    }

    if (lastIndex < lineText.length) {
      parts.push({ text: lineText.substring(lastIndex), isResource: false });
    }

    if (parts.length === 0) {
      parts.push({ text: lineText, isResource: false });
    }

    // Apply search query highlighting on top of segments
    return parts.map((part, pIdx) => {
      if (part.isResource) {
        return (
          <button
            key={pIdx}
            onClick={() => onResourceClick?.(part.text)}
            className="text-[var(--color-plan-resource)] underline font-semibold hover:text-[var(--color-brand-primary)] focus:outline-none focus:ring-1 focus:ring-[var(--color-brand-primary)] px-0.5 rounded cursor-pointer text-left inline-block"
            aria-label={`View details for ${part.text}`}
          >
            {part.text}
          </button>
        );
      }

      if (!searchQuery) return <span key={pIdx}>{part.text}</span>;

      // Highlight search match
      const escapedQuery = searchQuery.replace(/[/\-\\^$*+?.()|[\]{}]/g, '\\$&');
      const subParts = part.text.split(new RegExp(`(${escapedQuery})`, 'gi')); // nosemgrep
      return (
        <span key={pIdx}>
          {subParts.map((subPart, sIdx) =>
            subPart.toLowerCase() === searchQuery.toLowerCase() ? (
              <mark key={sIdx} className="bg-slate-700 text-amber-300 font-bold px-0.5 rounded">
                {subPart}
              </mark>
            ) : (
              subPart
            )
          )}
        </span>
      );
    });
  };

  // --- Structured real-plan branch ------------------------------------------
  if (structured && planData) {
    return (
      <Card
        padding="none"
        className={`overflow-hidden border border-slate-800 bg-white dark:bg-[var(--color-tofu-bg)] rounded-xl ${className}`}
      >
        <TofuStructuredPlan
          plan={planData}
          meta={planMeta}
          onApprove={onApprove}
          onRevoke={onRevoke}
          approvalPending={approvalPending}
          onResourceClick={onResourceClick}
        />
      </Card>
    );
  }

  return (
    <Card padding="none" className={`overflow-hidden border border-slate-800 bg-[var(--color-tofu-bg)] rounded-xl ${className}`}>
      {/* Header toolbar */}
      <div className="flex items-center gap-3 px-4 py-3 border-b border-slate-800 bg-slate-950/60 select-none">
        <span className="text-xs font-black uppercase tracking-widest text-slate-400">
          {mode.toUpperCase()} OUTPUT
        </span>

        {/* Search */}
        <div className="relative flex-1 max-w-xs ml-auto">
          <Search className="w-3.5 h-3.5 text-slate-500 absolute left-2.5 top-1/2 -translate-y-1/2" />
          <input
            type="text"
            placeholder="Filter lines..."
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            className="w-full pl-8 pr-3 py-1.5 bg-slate-900/60 border border-slate-800 text-xs text-slate-300 rounded-lg outline-none focus:border-[var(--color-brand-primary)] focus:ring-1 focus:ring-[var(--color-brand-primary)] transition"
            aria-label="Filter plan output"
          />
        </div>

        {/* Copy & Export */}
        <button
          onClick={handleCopy}
          className="p-1.5 hover:bg-slate-900/80 text-slate-400 hover:text-slate-200 rounded-lg transition"
          title="Copy raw output"
        >
          {copied ? <Check className="w-4 h-4 text-green-500" /> : <Copy className="w-4 h-4" />}
        </button>
        <button
          onClick={handleExport}
          className="p-1.5 hover:bg-slate-900/80 text-slate-400 hover:text-slate-200 rounded-lg transition"
          title="Export output"
        >
          <Download className="w-4 h-4" />
        </button>
      </div>

      {/* Main output console */}
      <div
        ref={containerRef}
        className="overflow-y-auto p-4 font-mono leading-relaxed min-h-[150px] max-h-[500px]"
        style={{
          fontFamily: 'var(--size-tofu-font)',
          fontSize: 'var(--size-tofu-font-size)',
          lineHeight: 'var(--size-tofu-line-height)',
        }}
        role="log"
        aria-live={isLive ? 'polite' : 'off'}
        aria-label="OpenTofu Console Logs"
      >
        {visibleLines.length === 0 ? (
          <div className="flex items-center justify-center h-48 text-[var(--color-text-muted)] italic text-sm">
            {searchQuery ? 'No matching plan lines found' : 'No plan output available'}
          </div>
        ) : (
          <div className="space-y-0.5">
            {visibleLines.map(({ line, originalIndex }) => {
              const lineStyle = getLineStyle(line);
              return (
                <div
                  key={originalIndex}
                  className={`flex items-start gap-4 px-2 py-0.5 rounded transition hover:bg-[var(--color-console-line-highlight)] ${
                    lineStyle.className
                  } ${isLive ? 'animate-[console-log-enter_150ms_ease-out]' : ''}`}
                >
                  <span className="text-slate-700 dark:text-slate-600 select-none font-bold tabular-nums w-8 text-right shrink-0">
                    {originalIndex + 1}
                  </span>
                  <pre className="flex-1 whitespace-pre-wrap break-all pr-4">
                    <code>{renderLineContent(line)}</code>
                  </pre>
                </div>
              );
            })}
          </div>
        )}
        <div ref={bottomRef} />
      </div>

      {/* Collapsible "Show More" banner */}
      {filteredLines.length > maxLines && !searchQuery && (
        <div className="border-t border-slate-800 bg-slate-950/40 p-2 text-center">
          <button
            onClick={() => setShowAll(!showAll)}
            className="inline-flex items-center gap-1.5 px-4 py-1.5 text-xs font-bold text-[var(--color-brand-primary)] hover:text-[var(--color-brand-primary-hover)] transition"
          >
            {showAll ? (
              <>
                Show Less <ChevronUp className="w-3.5 h-3.5" />
              </>
            ) : (
              <>
                Show All ({filteredLines.length} lines) <ChevronDown className="w-3.5 h-3.5" />
              </>
            )}
          </button>
        </div>
      )}
    </Card>
  );
};

export default TofuPlanOutput;