// SPDX-License-Identifier: MPL-2.0
/**
 * Card P2.2 — the CM dry-run half of the combined review drawer.
 *
 * Honesty doctrine: the success doc renders as pass/fail exactly as the server
 * reported (`ok`, `exit_code`, `output_tail` verbatim); honest statuses render
 * as informational blocks quoting the server sentence — never a crash, never a
 * dressed-up success. Every non-success state explains that approving signs
 * the infrastructure plan and records this status for audit.
 */
import React from 'react';
import { AlertTriangle, CheckCircle2, FileWarning, RefreshCw, XCircle } from 'lucide-react';
import { SimulatedWatermarkBadge } from '../ui/SimulatedWatermarkBadge';
import type { ConfigPreview, ConfigPreviewDoc, ConfigPreviewHonest } from '../services/tofuPlanService';

const CM_WATERMARK_LABEL = 'SIMULATED \u00b7 container dry-run';
const CM_WATERMARK_TITLE =
  'The dry-run executes in a container-native sandbox profile. Nothing touches a real cloud.';

const LOCKED_COPY =
  'The dry-run preview could not run. Approving signs the infrastructure plan and records this status for audit.';

// Chef copy map (F4): chef has NO native noop \u2014 the sandbox verify re-runs the
// converge command as an idempotency proof, so nothing here may say "dry-run"
// or present the run as a simulated apply. Everything non-chef stays byte-identical.
const CHEF_HEADING = 'Configuration management sandbox preview';
const CHEF_WATERMARK_LABEL = 'SANDBOXED \u00b7 container-native';
const CHEF_WATERMARK_TITLE =
  'Chef has no native noop: the recipe is re-run inside a throwaway sandbox container as an idempotency proof. Nothing touches a real cloud \u2014 this is not a simulated apply.';
const CHEF_LOCKED_COPY =
  'The sandbox preview could not run. Approving signs the infrastructure plan and records this status for audit.';

const shortHash = (hash?: string | null): string =>
  hash && hash.length >= 12 ? `${hash.slice(0, 12)}\u2026` : hash || '';

const isHonest = (preview: ConfigPreview): preview is ConfigPreviewHonest =>
  Boolean(preview) && typeof (preview as ConfigPreviewHonest).status === 'string';

const RegenerateButton: React.FC<{ onRegenerate: () => void; regenerating?: boolean; label?: string }> = ({
  onRegenerate,
  regenerating = false,
  label = 'Re-run dry-run',
}) => (
  <button
    type="button"
    onClick={onRegenerate}
    disabled={regenerating}
    data-testid="config-preview-regenerate"
    className="inline-flex items-center gap-1.5 px-2.5 py-1 text-xs font-bold rounded-md border border-slate-300 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 transition-all active:scale-95"
  >
    <RefreshCw size={12} className={regenerating ? 'animate-spin' : ''} />
    {regenerating ? 'Re-running\u2026' : label}
  </button>
);

const ToolPill: React.FC<{ tool: string }> = ({ tool }) => (
  <span className="inline-flex items-center rounded-full bg-slate-100 dark:bg-slate-700 px-2.5 py-0.5 text-xs font-bold uppercase tracking-wide text-slate-600 dark:text-slate-300">
    {tool}
  </span>
);

interface PanelShellProps {
  children: React.ReactNode;
  /** Chef honesty mode: sandbox-preview heading + watermark instead of dry-run copy. */
  chef?: boolean;
}

const PanelShell: React.FC<PanelShellProps> = ({ children, chef = false }) => (
  <div
    data-testid="config-preview-panel"
    className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/40 px-3 py-2.5 mt-3"
  >
    <div className="flex flex-wrap items-center gap-2 mb-1">
      <h4 className="text-xs font-bold text-slate-700 dark:text-slate-300">
        {chef ? CHEF_HEADING : 'Configuration management dry-run'}
      </h4>
      <SimulatedWatermarkBadge
        compact
        label={chef ? CHEF_WATERMARK_LABEL : CM_WATERMARK_LABEL}
        title={chef ? CHEF_WATERMARK_TITLE : CM_WATERMARK_TITLE}
      />
    </div>
    {children}
  </div>
);

const SuccessPreview: React.FC<{ doc: ConfigPreviewDoc; tool?: string | null }> = ({ doc, tool }) => {
  const passed = doc.ok && !doc.timed_out;
  const chef = String(tool ?? doc.tool ?? '').trim().toLowerCase() === 'chef';
  const passLabel = chef ? 'Sandbox check passed' : 'Dry-run passed';
  const failLabel = chef ? 'Sandbox check failed' : 'Dry-run failed';
  const timeoutLabel = chef ? 'Sandbox check timed out' : 'Dry-run timed out';
  return (
    <div>
      <div className="flex flex-wrap items-center gap-2">
        {tool && <ToolPill tool={tool} />}
        {passed ? (
          <span
            data-testid="config-preview-pass"
            className="inline-flex items-center gap-1 text-xs font-bold text-emerald-600 dark:text-emerald-400"
          >
            <CheckCircle2 size={13} /> {passLabel} (exit {doc.exit_code ?? 'null'})
          </span>
        ) : (
          <span
            data-testid="config-preview-fail"
            className="inline-flex items-center gap-1 text-xs font-bold text-red-600 dark:text-red-400"
          >
            <XCircle size={13} />
            {doc.timed_out ? timeoutLabel : failLabel} (exit {doc.exit_code ?? 'null'})
          </span>
        )}
      </div>

      {typeof doc.note === 'string' && doc.note.trim() !== '' && (
        <p
          data-testid="config-preview-note"
          className="mt-1.5 border-l-2 border-sky-400 dark:border-sky-600 pl-2 text-[11px] text-slate-500 dark:text-slate-400"
        >
          {doc.note}
        </p>
      )}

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

const HonestStatusBlock: React.FC<{ honest: ConfigPreviewHonest; onRegenerate?: () => void; regenerating?: boolean; chef?: boolean }> = ({
  honest,
  onRegenerate,
  regenerating = false,
  chef = false,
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
      <p className="mt-1 text-[11px] opacity-80">{chef ? CHEF_LOCKED_COPY : LOCKED_COPY}</p>
      {onRegenerate && (
        <div className="mt-1.5">
          <RegenerateButton
            onRegenerate={onRegenerate}
            regenerating={regenerating}
            {...(chef ? { label: 'Re-run sandbox check' } : {})}
          />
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
  // Chef honesty mode (F4): the tool PROP wins over the doc's own `tool` field;
  // unknown tools (null preview / honest doc without tool) keep today's copy.
  const chef = String(tool ?? preview?.tool ?? '').trim().toLowerCase() === 'chef';
  const lockedCopy = chef ? CHEF_LOCKED_COPY : LOCKED_COPY;
  const regenLabel = chef ? 'Re-run sandbox check' : undefined;
  if (!preview) {
    return (
      <PanelShell chef={chef}>
        <div
          data-testid="config-preview-missing"
          className="rounded-lg border border-dashed border-slate-300 dark:border-slate-700 px-3 py-2 text-xs text-slate-500 dark:text-slate-400"
        >
          <p className="font-semibold">Preview not generated yet.</p>
          <p className="mt-0.5">{lockedCopy}</p>
          {onRegenerate && (
            <div className="mt-1.5">
              <RegenerateButton
                onRegenerate={onRegenerate}
                regenerating={regenerating}
                {...(regenLabel ? { label: regenLabel } : {})}
              />
            </div>
          )}
        </div>
      </PanelShell>
    );
  }

  if (isHonest(preview)) {
    return (
      <PanelShell chef={chef}>
        <HonestStatusBlock
          honest={preview}
          {...(onRegenerate ? { onRegenerate } : {})}
          regenerating={regenerating}
          chef={chef}
        />
      </PanelShell>
    );
  }

  return (
    <PanelShell chef={chef}>
      <SuccessPreview doc={preview} tool={tool ?? preview.tool} />
      {!preview.ok && onRegenerate && (
        <div className="mt-1.5">
          <RegenerateButton
            onRegenerate={onRegenerate}
            regenerating={regenerating}
            {...(regenLabel ? { label: regenLabel } : {})}
          />
        </div>
      )}
    </PanelShell>
  );
};

export default ConfigPreviewPanel;
