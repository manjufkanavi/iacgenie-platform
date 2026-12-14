// SPDX-License-Identifier: MPL-2.0
import React, { useMemo, useState } from 'react';
import { motion } from 'framer-motion';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Spinner from '../ui/Spinner';
import { ShieldCheck, CheckCircle2, XCircle, Loader2, ArrowUp } from 'lucide-react';

export interface InlineReviewPanelProps {
  onApprove: () => void;
  onAbort: () => void;
  isLoading?: boolean;
  refinedSpec?: any;
}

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
              className="rounded-full bg-[#f1f5f9] dark:bg-[#334155] px-2.5 py-1 text-xs font-medium text-[#475569] dark:text-[#cbd5e1]"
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
          <li key={idx} className="text-sm text-[#1e293b] dark:text-[#e2e8f0]">
            {isPlainObject(item) ? <SpecEntryValue value={item} depth={depth} /> : String(item)}
          </li>
        ))}
      </ul>
    );
  }
  if (isPlainObject(value)) {
    if (depth >= MAX_DEPTH) {
      return (
        <p className="text-sm text-[#1e293b] dark:text-[#e2e8f0] mt-1">{JSON.stringify(value)}</p>
      );
    }
    return (
      <dl className="border-l-2 border-[#fde68a] dark:border-[#78350f]/50 pl-3 mt-1">
        {Object.entries(value).map(([key, child]) => (
          <div key={key} className="mt-1.5">
            <dt className="text-xs font-semibold text-[#64748b] dark:text-[#94a3b8]">{key}</dt>
            <dd>
              <SpecEntryValue value={child} depth={depth + 1} />
            </dd>
          </div>
        ))}
      </dl>
    );
  }
  return <p className="text-sm text-[#1e293b] dark:text-[#e2e8f0] mt-0.5">{String(value)}</p>;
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
              className="rounded-xl border border-[#fde68a]/60 dark:border-[#78350f]/40 bg-white/70 dark:bg-[#1e293b]/60 p-3"
            >
              <p className="text-[11px] font-bold uppercase tracking-wide text-[#b45309]">{fact.label}</p>
              <p className="text-sm font-semibold text-[#0f172a] dark:text-white truncate">{fact.value}</p>
            </div>
          ))}
          {resourceCount !== null && (
            <div className="rounded-xl border border-[#fde68a]/60 dark:border-[#78350f]/40 bg-white/70 dark:bg-[#1e293b]/60 p-3">
              <p className="text-[11px] font-bold uppercase tracking-wide text-[#b45309]">Resources</p>
              <p className="text-sm font-semibold text-[#0f172a] dark:text-white">{resourceCount}</p>
            </div>
          )}
        </div>
      )}

      <dl className="mt-2">
        {visibleEntries.map(([key, value]) => (
          <div key={key}>
            <dt className="text-[11px] font-bold uppercase tracking-wide text-[#92400e] dark:text-[#fcd34d] mt-4">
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
          className="mt-3 text-xs font-semibold text-[#ea580c] hover:underline"
        >
          Show full specification
        </button>
      )}

      <details className="mt-4 w-full">
        <summary className="cursor-pointer select-none text-xs font-semibold text-[#64748b] dark:text-[#94a3b8] hover:text-[#475569] dark:hover:text-[#cbd5e1]">
          View raw JSON
        </summary>
        <pre className="mt-2 bg-[#0f172a] rounded-lg p-3 text-xs font-mono text-[#e2e8f0] max-h-64 overflow-auto whitespace-pre-wrap break-words">
          {rawText}
        </pre>
      </details>
    </div>
  );
};

/** Parse `refinedSpec` (string-or-object) defensively; null means "cannot summarize". */
const parseSpec = (input: unknown): { parsed: Record<string, unknown> | null; rawText: string } => {
  try {
    if (typeof input === 'string') {
      const trimmed = input.trim();
      if (!trimmed) return { parsed: null, rawText: input };
      const parsedJson = JSON.parse(trimmed);
      return isPlainObject(parsedJson)
        ? { parsed: parsedJson, rawText: JSON.stringify(parsedJson, null, 2) }
        : { parsed: null, rawText: trimmed };
    }
    if (isPlainObject(input)) {
      return { parsed: input, rawText: JSON.stringify(input, null, 2) };
    }
    return { parsed: null, rawText: String(input ?? '') };
  } catch {
    return { parsed: null, rawText: typeof input === 'string' ? input : JSON.stringify(input, null, 2) };
  }
};

const InlineReviewPanel: React.FC<InlineReviewPanelProps> = ({
  onApprove,
  onAbort,
  isLoading = false,
  refinedSpec,
}) => {
  const [confirmingAbort, setConfirmingAbort] = useState(false);
  const { parsed, rawText } = useMemo(() => parseSpec(refinedSpec), [refinedSpec]);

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
            <div className="w-9 h-9 rounded-xl bg-[#fef3c7] dark:bg-[#78350f]/40 flex items-center justify-center text-[#b45309] dark:text-[#fbbf24]">
              <ShieldCheck size={18} />
            </div>
          </div>
          <div className="flex-1 w-full overflow-hidden">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-lg font-bold text-gray-900 dark:text-gray-100">Human Review Required</h2>
              <span className="rounded-full bg-[#fffbeb] dark:bg-[#451a03]/40 border border-[#fde68a] dark:border-[#78350f]/40 text-[#b45309] dark:text-[#fbbf24] px-2.5 py-1 text-[11px] font-bold uppercase tracking-wide">
                Awaiting your approval
              </span>
            </div>
            <p className="text-sm font-normal text-[#475569] dark:text-[#94a3b8] max-w-2xl mt-1 mb-4">
              Review the specification below. Approving starts code generation — you can still review every file before deploying.
            </p>

            {refinedSpec == null ? (
              // Honest loading state — never render the gate bodyless.
              <div className="rounded-xl border border-dashed border-[#fde68a] dark:border-[#78350f]/50 bg-white/50 dark:bg-[#1e293b]/40 p-4 flex items-center gap-2.5">
                <Spinner size="sm" />
                <span className="text-[13px] font-medium text-[#92400e] dark:text-[#fcd34d]">
                  Specification is still loading…
                </span>
              </div>
            ) : parsed ? (
              <SpecSummary spec={parsed} rawText={rawText} />
            ) : (
              // Parse failure escape hatch — show the payload verbatim.
              <div className="bg-[#0f172a] rounded-lg p-3 max-h-64 overflow-y-auto w-full">
                <pre className="text-xs font-mono text-[#e2e8f0] whitespace-pre-wrap break-words">{rawText}</pre>
              </div>
            )}

            <a
              href="#design-review-panel"
              onClick={(event) => {
                event.preventDefault();
                document
                  .getElementById('design-review-panel')
                  ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
              }}
              className="mt-3 inline-flex items-center gap-1.5 text-xs font-semibold text-[#b45309] dark:text-[#fbbf24] hover:underline"
            >
              <ArrowUp size={14} />
              View architecture diagram
            </a>
          </div>
        </div>

        <div className="border-t border-amber-100 dark:border-amber-900/30 pt-4 mt-6 flex items-center justify-end gap-3">
          {!confirmingAbort ? (
            <>
              <span className="mr-auto hidden sm:block text-xs font-normal text-[#92400e] dark:text-[#fbbf24]">
                Approval resumes the pipeline automatically.
              </span>
              {/* Destructive actions get friction: two-step inline confirm. */}
              <button
                type="button"
                onClick={() => setConfirmingAbort(true)}
                disabled={isLoading}
                className="text-[#dc2626] hover:bg-[#fef2f2] dark:hover:bg-[#450a0a]/30 rounded-lg h-9 px-3 text-[13px] font-semibold inline-flex items-center gap-2 transition-colors disabled:opacity-50"
              >
                <XCircle size={15} />
                Abort Pipeline
              </button>
              <Button
                variant="primary"
                onClick={onApprove}
                disabled={isLoading}
                className="bg-[#f97316] hover:bg-[#ea580c] text-white border-transparent shadow-sm focus-visible:ring-2 ring-[#f97316] ring-offset-2"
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
              <span className="mr-auto text-[13px] font-semibold text-[#b91c1c]">
                Abort and discard this run?
              </span>
              <button
                type="button"
                onClick={() => setConfirmingAbort(false)}
                className="rounded-lg h-8 px-3 text-xs font-semibold text-[#64748b] dark:text-[#94a3b8] hover:bg-[#f1f5f9] dark:hover:bg-[#334155] transition-colors"
              >
                Keep reviewing
              </button>
              <button
                type="button"
                onClick={onAbort}
                className="bg-[#dc2626] hover:bg-[#b91c1c] text-white rounded-lg h-8 px-3 text-xs font-semibold transition-colors"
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
