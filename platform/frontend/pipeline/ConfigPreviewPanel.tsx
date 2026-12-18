// SPDX-License-Identifier: MPL-2.0
/**
 * Card P2.2 — the CM dry-run half of the combined review drawer.
 *
 * Honesty doctrine: the success doc renders as pass/fail exactly as the server
 * reported (`ok`, `exit_code`, `output_tail` verbatim); honest statuses render
 * as informational blocks quoting the server sentence — never a crash, never a
 * dressed-up success. Every non-success state says approval stays locked until
 * the dry-run preview succeeds (the backend 409 remains the ultimate arbiter).
 */
import React from 'react';
import { AlertTriangle, CheckCircle2, FileWarning, RefreshCw, XCircle } from 'lucide-react';
import { SimulatedWatermarkBadge } from '../ui/SimulatedWatermarkBadge';
import type { ConfigPreview, ConfigPreviewDoc, ConfigPreviewHonest } from '../services/tofuPlanService';

const CM_WATERMARK_LABEL = 'SIMULATED \u00b7 container dry-run';
const CM_WATERMARK_TITLE =
  'The dry-run executes in a container-native sandbox profile. Nothing touches a real cloud.';

const LOCKED_COPY = 'Approval stays locked until the dry-run preview succeeds.';

const shortHash = (hash?: string | null): string =>
  hash && hash.length >= 12 ? `${hash.slice(0, 12)}\u2026` : hash || '';

const isHonest = (preview: ConfigPreview): preview is ConfigPreviewHonest =>
  Boolean(preview) && typeof (preview as ConfigPreviewHonest).status === 'string';

const RegenerateButton: React.FC<{ onRegenerate: () => void; regenerating?: boolean }> = ({
  onRegenerate,
  regenerating = false,
}) => (
  <button
    type="button"
    onClick={onRegenerate}
    disabled={regenerating}
    data-testid="config-preview-regenerate"
    className="inline-flex items-center gap-1.5 px-2.5 py-1 text-xs font-bold rounded-md border border-slate-300 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 transition-all active:scale-95"
  >
    <RefreshCw size={12} className={regenerating ? 'animate-spin' : ''} />
    {regenerating ? 'Re-running\u2026' : 'Re-run dry-run'}
  </button>
);

const ToolPill: React.FC<{ tool: string }> = ({ tool }) => (
  <span className="inline-flex items-center rounded-full bg-slate-100 dark:bg-slate-700 px-2.5 py-0.5 text-xs font-bold uppercase tracking-wide text-slate-600 dark:text-slate-300">
    {tool}
  </span>
);

interface PanelShellProps {
  children: React.ReactNode;
}

const PanelShell: React.FC<PanelShellProps> = ({ children }) => (
  <div
    data-testid="config-preview-panel"
    className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/40 px-3 py-2.5 mt-3"
  >
    <div className="flex flex-wrap items-center gap-2 mb-1">
      <h4 className="text-xs font-bold text-slate-700 dark:text-slate-300">
        Configuration management dry-run
      </h4>
      <SimulatedWatermarkBadge compact label={CM_WATERMARK_LABEL} title={CM_WATERMARK_TITLE} />
    </div>
    {children}
  </div>
);

const SuccessPreview: React.FC<{ doc: ConfigPreviewDoc; tool?: string | null }> = ({ doc, tool }) => {
  const passed = doc.ok && !doc.timed_out;
  return (
    <div>
      <div className="flex flex-wrap items-center gap-2">
        {tool && <ToolPill tool={tool} />}
        {passed ? (
          <span
            data-testid="config-preview-pass"
            className="inline-flex items-center gap-1 text-xs font-bold text-emerald-600 dark:text-emerald-400"
          >
            <CheckCircle2 size={13} /> Dry-run passed (exit {doc.exit_code ?? 'null'})
          </span>
        ) : (
          <span
            data-testid="config-preview-fail"
            className="inline-flex items-center gap-1 text-xs font-bold text-red-600 dark:text-red-400"
          >
            <XCircle size={13} />
            {doc.timed_out ? 'Dry-run timed out' : 'Dry-run failed'} (exit {doc.exit_code ?? 'null'})
          </span>
        )}
      </div>

      <details className="mt-1.5 w-full" open={!passed}>
        <summary className="cursor-pointer select-none text-xs font-semibold text-slate-500 dark:text-slate-400 hover:text-slate-600 dark:hover:text-slate-300">
          Output tail
        </summary>
        <pre
          data-testid="config-preview-output-tail"
          className="mt-1 bg-slate-900 rounded-lg p-2.5 text-xs font-mono text-slate-200 max-h-48 overflow-auto whitespace-pre-wrap break-words"
        >
          {doc.output_tail}
        </pre>
      </details>

      <p className="mt-1.5 text-[11px] text-slate-500 dark:text-slate-400 flex flex-wrap gap-x-3 gap-y-0.5">
        {doc.profile && <span>profile: {doc.profile}</span>}
        {doc.node_topology && <span>topology: {doc.node_topology}</span>}
        <span>targets: {doc.targets.length}</span>
        {doc.generated_at && <span>generated: {doc.generated_at}</span>}
        {doc.sha256 && <span>sha256: {shortHash(doc.sha256)}</span>}
      </p>
    </div>
  );
};

const HonestStatusBlock: React.FC<{ honest: ConfigPreviewHonest; onRegenerate?: () => void; regenerating?: boolean }> = ({
  honest,
  onRegenerate,
  regenerating = false,
}) => {
  let title: string;
  let tone: 'amber' | 'red';
  if (honest.status === 'no_playbook') {
    title = 'No generated playbook found for this configuration component';
    tone = 'amber';
  } else if (honest.status === 'sim_disabled') {
    title = 'CM sandbox disabled for this project';
    tone = 'amber';
  } else {
    title = 'Preview failed';
    tone = 'red';
  }
  const Icon = honest.status === 'error' ? AlertTriangle : FileWarning;
  const toneClasses =
    tone === 'red'
      ? 'border-red-300 dark:border-red-900/60 bg-red-50 dark:bg-red-950/20 text-red-700 dark:text-red-400'
      : 'border-amber-200 dark:border-amber-900/50 bg-amber-50 dark:bg-amber-950/20 text-amber-700 dark:text-amber-400';

  return (
    <div
      data-testid={`config-preview-honest-${honest.status}`}
      className={`rounded-lg border px-3 py-2 ${toneClasses}`}
    >
      <div className="flex items-center gap-1.5 text-xs font-bold">
        <Icon size={13} aria-hidden="true" />
        {title}
      </div>
      {honest.detail && (
        <p data-testid="config-preview-detail" className="mt-1 text-xs font-mono break-words">
          {honest.detail}
        </p>
      )}
      <p className="mt-1 text-[11px] opacity-80">{LOCKED_COPY}</p>
      {onRegenerate && (
        <div className="mt-1.5">
          <RegenerateButton onRegenerate={onRegenerate} regenerating={regenerating} />
        </div>
      )}
    </div>
  );
};

export interface ConfigPreviewPanelProps {
  /** The server's config_preview value (success doc, honest status, or null). */
  preview: ConfigPreview;
  /** Optional tool override (falls back to the doc's own `tool` field). */
  tool?: string | null;
  /** Powers the Re-run affordance (GET ?force=1) for honest/missing statuses. */
  onRegenerate?: () => void;
  regenerating?: boolean;
}

const ConfigPreviewPanel: React.FC<ConfigPreviewPanelProps> = ({
  preview,
  tool,
  onRegenerate,
  regenerating = false,
}) => {
  if (!preview) {
    return (
      <PanelShell>
        <div
          data-testid="config-preview-missing"
          className="rounded-lg border border-dashed border-slate-300 dark:border-slate-700 px-3 py-2 text-xs text-slate-500 dark:text-slate-400"
        >
          <p className="font-semibold">Preview not generated yet.</p>
          <p className="mt-0.5">{LOCKED_COPY}</p>
          {onRegenerate && (
            <div className="mt-1.5">
              <RegenerateButton onRegenerate={onRegenerate} regenerating={regenerating} />
            </div>
          )}
        </div>
      </PanelShell>
    );
  }

  if (isHonest(preview)) {
    return (
      <PanelShell>
        <HonestStatusBlock
          honest={preview}
          {...(onRegenerate ? { onRegenerate } : {})}
          regenerating={regenerating}
        />
      </PanelShell>
    );
  }

  return (
    <PanelShell>
      <SuccessPreview doc={preview} tool={tool ?? preview.tool} />
      {!preview.ok && onRegenerate && (
        <div className="mt-1.5">
          <RegenerateButton onRegenerate={onRegenerate} regenerating={regenerating} />
        </div>
      )}
    </PanelShell>
  );
};

export default ConfigPreviewPanel;
