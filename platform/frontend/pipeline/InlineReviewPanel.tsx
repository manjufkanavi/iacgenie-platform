// SPDX-License-Identifier: MPL-2.0
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { motion } from 'framer-motion';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Spinner from '../ui/Spinner';
import CompositeSpecCards from './CompositeSpecCards';
import { parseSpecPayload, isCompositeSpec } from './compositeSpec';
import { ShieldCheck, CheckCircle2, XCircle, Loader2, ArrowUp } from 'lucide-react';
import DesignReviewPanel from './DesignReviewPanel';
import type { DiagramInfo } from '../types';

export interface InlineReviewPanelProps {
  onApprove: () => void;
  onAbort: () => void;
  isLoading?: boolean;
  refinedSpec?: any;
  /** T6 — when non-null, the architecture diagram embeds inside this card. */
  diagram?: DiagramInfo | null;
  sessionId?: string;
  onReexported?: () => void;
  editorUrl?: string;
  /** BUG 3 — test seam for the pending-gate window (default 8 minutes). */
  gateWindowMs?: number;
}

/** BUG 3 — pending-diagram gate window; after it expires Approve unlocks
 *  with an honest warning (dropped diagram tasks must never block forever). */
const DEFAULT_GATE_WINDOW_MS = 8 * 60_000;

// ---------------------------------------------------------------------------
// SpecSummary — structured, defensive rendering of the review payload.
// `refinedSpec` arrives as string-or-object (untyped seam); EVERY access is
// optional and nothing here may throw — a parse failure falls through to the
// raw JSON escape hatch instead of blanking the highest-stakes gate.
// ---------------------------------------------------------------------------

const MAX_DEPTH = 3;
const VISIBLE_LINE_LIMIT = 24;
const RESOURCE_ARRAY_KEYS = ['resources', 'services', 'modules', 'components'];
const FACT_KEYS = ['provider', 'region', 'model'] as const;

/** Walk a bounded tree looking for the first scalar value under any key. */
const findFact = (node: unknown, key: string, depth = 0): string | null => {
  if (!node || typeof node !== 'object' || depth > MAX_DEPTH) return null;
  const record = node as Record<string, unknown>;
  const direct = record[key];
  if (typeof direct === 'string' || typeof direct === 'number') return String(direct);
  for (const value of Object.values(record)) {
    const found = findFact(value, key, depth + 1);
    if (found !== null) return found;
  }
  return null;
};

/** Sum lengths of arrays named resources/services/modules/components (never fabricated). */
const countResources = (node: unknown, depth = 0): number | null => {
  if (!node || typeof node !== 'object' || depth > MAX_DEPTH) return null;
  if (Array.isArray(node)) {
    let total = 0;
    for (const item of node) {
      const nested = countResources(item, depth + 1);
      if (nested !== null) total += nested;
    }
    return total;
  }
  const record = node as Record<string, unknown>;
  let total: number | null = null;
  for (const [key, value] of Object.entries(record)) {
    if (RESOURCE_ARRAY_KEYS.includes(key) && Array.isArray(value)) {
      total = (total ?? 0) + value.length;
    }
    const nested = countResources(value, depth + 1);
    if (nested !== null) total = (total ?? 0) + nested;
  }
  return total;
};

const isPlainObject = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value);

const SpecEntryValue: React.FC<{ value: unknown; depth: number }> = ({ value, depth }) => {
  if (Array.isArray(value)) {
    const scalars = value.filter(
      (item) => typeof item === 'string' || typeof item === 'number' || typeof item === 'boolean',
    );
    if (scalars.length === value.length) {
      return (
        <div className="flex flex-wrap gap-1.5 mt-1">
          {scalars.map((item, idx) => (
            <span
              key={idx}
              className="rounded-full bg-slate-100 dark:bg-slate-700 px-2.5 py-1 text-xs font-medium text-slate-600 dark:text-slate-300"
            >
              {String(item)}
            </span>
          ))}
        </div>
      );
    }
    return (
      <ul className="mt-1 space-y-1 list-disc pl-4">
        {value.map((item, idx) => (
          <li key={idx} className="text-sm text-slate-800 dark:text-slate-200">
            {isPlainObject(item) ? <SpecEntryValue value={item} depth={depth} /> : String(item)}
          </li>
        ))}
      </ul>
    );
  }
  if (isPlainObject(value)) {
    if (depth >= MAX_DEPTH) {
      return (
        <p className="text-sm text-slate-800 dark:text-slate-200 mt-1">{JSON.stringify(value)}</p>
      );
    }
    return (
      <dl className="border-l-2 border-amber-200 dark:border-amber-900/50 pl-3 mt-1">
        {Object.entries(value).map(([key, child]) => (
          <div key={key} className="mt-1.5">
            <dt className="text-xs font-semibold text-slate-500 dark:text-slate-400">{key}</dt>
            <dd>
              <SpecEntryValue value={child} depth={depth + 1} />
            </dd>
          </div>
        ))}
      </dl>
    );
  }
  return <p className="text-sm text-slate-800 dark:text-slate-200 mt-0.5">{String(value)}</p>;
};

const SpecSummary: React.FC<{ spec: Record<string, unknown>; rawText: string }> = ({ spec, rawText }) => {
  const [showFull, setShowFull] = useState(false);

  const facts = useMemo(
    () =>
      FACT_KEYS.map((key) => ({ label: key as string, value: findFact(spec, key) })).filter(
        (fact) => fact.value !== null,
      ) as Array<{ label: string; value: string }>, 
    [spec],
  );
  const resourceCount = useMemo(() => countResources(spec), [spec]);
  const entries = Object.entries(spec);
  const truncated = !showFull && entries.length > VISIBLE_LINE_LIMIT;
  const visibleEntries = truncated ? entries.slice(0, VISIBLE_LINE_LIMIT) : entries;

  return (
    <div className="w-full">
      {(facts.length > 0 || resourceCount !== null) && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
          {facts.map((fact) => (
            <div
              key={fact.label}
              className="rounded-xl border border-amber-200/60 dark:border-amber-900/40 bg-white/70 dark:bg-slate-800/60 p-3"
            >
              <p className="text-xs font-bold uppercase tracking-wide text-amber-700">{fact.label}</p>
              <p className="text-sm font-semibold text-slate-900 dark:text-white truncate">{fact.value}</p>
            </div>
          ))}
          {resourceCount !== null && (
            <div className="rounded-xl border border-amber-200/60 dark:border-amber-900/40 bg-white/70 dark:bg-slate-800/60 p-3">
              <p className="text-xs font-bold uppercase tracking-wide text-amber-700">Resources</p>
              <p className="text-sm font-semibold text-slate-900 dark:text-white">{resourceCount}</p>
            </div>
          )}
        </div>
      )}

      <dl className="mt-2">
        {visibleEntries.map(([key, value]) => (
          <div key={key}>
            <dt className="text-xs font-bold uppercase tracking-wide text-amber-800 dark:text-amber-300 mt-4">
              {key}
            </dt>
            <dd>
              <SpecEntryValue value={value} depth={0} />
            </dd>
          </div>
        ))}
      </dl>
      {truncated && (
        <button
          type="button"
          onClick={() => setShowFull(true)}
          className="mt-3 text-xs font-semibold text-brand-primary-hover hover:underline"
        >
          Show full specification
        </button>
      )}

      <details className="mt-4 w-full">
        <summary className="cursor-pointer select-none text-xs font-semibold text-slate-500 dark:text-slate-400 hover:text-slate-600 dark:hover:text-slate-300">
          View raw JSON
        </summary>
        <pre className="mt-2 bg-slate-900 rounded-lg p-3 text-xs font-mono text-slate-200 max-h-64 overflow-auto whitespace-pre-wrap break-words">
          {rawText}
        </pre>
      </details>
    </div>
  );
};

const InlineReviewPanel: React.FC<InlineReviewPanelProps> = ({
  onApprove,
  onAbort,
  isLoading = false,
  refinedSpec,
  diagram,
  sessionId,
  onReexported,
  editorUrl,
  gateWindowMs,
}) => {
  const [confirmingAbort, setConfirmingAbort] = useState(false);
  const { parsed, rawText } = useMemo(() => parseSpecPayload(refinedSpec), [refinedSpec]);

  // BUG 3 — diagram-aware approve gate. `diagram === undefined` means the host
  // does not track diagram state at all (legacy PipelineDetailView usage):
  // zero-change behaviour there. Any PROVIDED diagram gates approval.
  const gateActive = diagram !== undefined;
  const diagramGateKey = diagram === undefined ? 'absent' : String(diagram?.status ?? 'null');
  const [gateWaitExpired, setGateWaitExpired] = useState(false);
  const gateDeadlineRef = useRef<number | null>(null);
  const blockingNow =
    gateActive && (diagram == null || diagram.status === 'pending') && !gateWaitExpired;
  const gateWarning =
    gateActive && !blockingNow && diagram?.status === 'error'
      ? 'Diagram generation failed — approving proceeds without it.'
      : gateActive && !blockingNow && (diagram == null || diagram.status === 'pending')
        ? 'Diagram is taking longer than expected — approving now proceeds without waiting for it.'
        : null;

  useEffect(() => {
    if (!gateActive) return;
    const blocking = diagram == null || diagram.status === 'pending';
    if (!blocking) {
      // Settled (ready/error) — clear any expiry so a later flip re-gates cleanly.
      gateDeadlineRef.current = null;
      setGateWaitExpired(false);
      return;
    }
    // Deadline latches at FIRST blocking observation; refetch churn (new object
    // identity per poll) must not restart the window.
    if (gateDeadlineRef.current === null) {
      gateDeadlineRef.current = Date.now() + (gateWindowMs ?? DEFAULT_GATE_WINDOW_MS);
    }
    const remaining = Math.max(0, gateDeadlineRef.current - Date.now());
    const timer = setTimeout(() => setGateWaitExpired(true), remaining);
    return () => clearTimeout(timer);
  }, [gateActive, diagramGateKey, gateWindowMs]);

  return (
    <motion.div
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: 'auto' }}
      exit={{ opacity: 0, height: 0 }}
      transition={{ type: 'spring', stiffness: 300, damping: 30 }}
      className="w-full overflow-hidden"
    >
      <Card className="w-full p-6 border-amber-200 dark:border-amber-900/50 bg-amber-50/30 dark:bg-amber-950/20 mb-6 rounded-2xl">
        <div className="flex items-start space-x-3 mb-6">
          <div className="mt-1 flex-shrink-0">
            <div className="w-9 h-9 rounded-xl bg-amber-100 dark:bg-amber-900/40 flex items-center justify-center text-amber-700 dark:text-amber-400">
              <ShieldCheck size={18} />
            </div>
          </div>
          <div className="flex-1 w-full overflow-hidden">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-lg font-bold text-gray-900 dark:text-gray-100">Human Review Required</h2>
              <span className="rounded-full bg-amber-50 dark:bg-amber-950/40 border border-amber-200 dark:border-amber-900/40 text-amber-700 dark:text-amber-400 px-2.5 py-1 text-xs font-bold uppercase tracking-wide">
                Awaiting your approval
              </span>
            </div>
            <p className="text-sm font-normal text-slate-600 dark:text-slate-400 max-w-2xl mt-1 mb-4">
              Review the specification below. Approving starts code generation — you can still review every file before deploying.
            </p>

            {refinedSpec == null ? (
              // Honest loading state — never render the gate bodyless.
              <div className="rounded-xl border border-dashed border-amber-200 dark:border-amber-900/50 bg-white/50 dark:bg-slate-800/40 p-4 flex items-center gap-2.5">
                <Spinner size="sm" />
                <span className="text-[13px] font-medium text-amber-800 dark:text-amber-300">
                  Specification is still loading…
                </span>
              </div>
            ) : parsed && isCompositeSpec(parsed) ? (
              // P2.2: composite sessions get the two labeled cards instead of
              // the generic key/value dump. Legacy flat specs NEVER land here.
              <CompositeSpecCards spec={parsed} />
            ) : parsed ? (
              <SpecSummary spec={parsed} rawText={rawText} />
            ) : (
              // Parse failure escape hatch — show the payload verbatim.
              <div className="bg-slate-900 rounded-lg p-3 max-h-64 overflow-y-auto w-full">
                <pre className="text-xs font-mono text-slate-200 whitespace-pre-wrap break-words">{rawText}</pre>
              </div>
            )}

            {diagram === undefined && (
              <a
                href="#design-review-panel"
                onClick={(event) => {
                  event.preventDefault();
                  document
                    .getElementById('design-review-panel')
                    ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
                }}
                className="mt-3 inline-flex items-center gap-1.5 text-xs font-semibold text-amber-700 dark:text-amber-400 hover:underline"
              >
                <ArrowUp size={14} />
                View architecture diagram
              </a>
            )}
          </div>
        </div>

        {diagram != null && (
          <DesignReviewPanel
            sessionId={sessionId ?? ''}
            diagram={diagram}
            onReexported={onReexported}
            editorUrl={editorUrl}
            embedded
          />
        )}

        <div className="border-t border-amber-100 dark:border-amber-900/30 pt-4 mt-6 flex items-center justify-end gap-3">
          {!confirmingAbort ? (
            <>
              <span
                data-testid="approve-gate-note"
                className="mr-auto hidden sm:flex items-center gap-2 text-xs font-normal text-amber-800 dark:text-amber-400"
              >
                {blockingNow ? (
                  <>
                    <Spinner size="xs" data-testid="approve-gate-spinner" />
                    Architecture diagram is still rendering — approval unlocks when it&apos;s ready.
                  </>
                ) : gateWarning ? (
                  gateWarning
                ) : (
                  'Approval resumes the pipeline automatically.'
                )}
              </span>
              {/* Destructive actions get friction: two-step inline confirm. */}
              <button
                type="button"
                onClick={() => setConfirmingAbort(true)}
                disabled={isLoading}
                className="text-red-600 hover:bg-red-50 dark:hover:bg-red-950/30 rounded-lg h-9 px-3 text-[13px] font-semibold inline-flex items-center gap-2 transition-colors disabled:opacity-50"
              >
                <XCircle size={15} />
                Abort Pipeline
              </button>
              <Button
                variant="primary"
                onClick={onApprove}
                disabled={isLoading || blockingNow}
                className="bg-brand-primary hover:bg-brand-primary-hover text-white border-transparent shadow-sm focus-visible:ring-2 ring-brand-primary ring-offset-2"
              >
                {isLoading ? (
                  <>
                    <Loader2 size={16} className="mr-2 inline animate-spin" />
                    Approving…
                  </>
                ) : (
                  <>
                    <CheckCircle2 size={16} className="mr-2 inline" />
                    Approve & Continue
                  </>
                )}
              </Button>
            </>
          ) : (
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              transition={{ duration: 0.15 }}
              className="w-full flex flex-wrap items-center justify-end gap-3"
            >
              <span className="mr-auto text-[13px] font-semibold text-red-700">
                Abort and discard this run?
              </span>
              <button
                type="button"
                onClick={() => setConfirmingAbort(false)}
                className="rounded-lg h-8 px-3 text-xs font-semibold text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 transition-colors"
              >
                Keep reviewing
              </button>
              <button
                type="button"
                onClick={onAbort}
                className="bg-red-600 hover:bg-red-700 text-white rounded-lg h-8 px-3 text-xs font-semibold transition-colors"
              >
                Yes, abort
              </button>
            </motion.div>
          )}
        </div>
      </Card>
    </motion.div>
  );
};

export default InlineReviewPanel;
