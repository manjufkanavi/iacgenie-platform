// SPDX-License-Identifier: MPL-2.0
/**
 * IdeTopBar — the approved "AI Infra IDE v2" workspace top bar
 * (design reference: iacgenie-monaco-ai-ide-v2.html, header#topbar).
 *
 * Segments mirror the mock exactly:
 *   brand + GENERATOR tag · session pill (project · job · connection state)
 *   · CLOUD segment (AWS/GCP/Azure) · CONFIG segment (None/Ansible/Chef/Puppet)
 *   · model chip · theme toggle.
 *
 * Every control is LIVE — no dead CTAs (UX-R2 rule):
 *   - CLOUD segment flips the generator provider (applies to the next run);
 *   - CONFIG segment opens Settings → Configuration Management (the J3 journey);
 *   - model chip is informational (model choice lives on the prompt canvas);
 *   - theme toggle is the shared P3b ThemeToggle.
 */
import React from 'react';
import ThemeToggle from '../components/ThemeToggle';

export const IDE_CLOUD_OPTIONS = ['AWS', 'GCP', 'Azure'] as const;
export const IDE_CM_OPTIONS = ['none', 'ansible', 'chef', 'puppet'] as const;

interface IdeTopBarProps {
  projectName?: string;
  jobId?: string;
  connected?: boolean;
  /** Current cloud provider label, e.g. 'AWS'. */
  provider?: string;
  onProviderChange?: (provider: string) => void;
  /** Project cm_tool, e.g. 'ansible' | 'none'. */
  cmTool?: string;
  onOpenCmSettings?: () => void;
  modelName?: string;
  /**
   * Compact mode for narrow-column embeds (max-w-3xl preview cards): renders
   * brand + session pill + theme toggle only, so the segment controls cannot
   * overflow a ~768px container. Full mode is for the wide results workspace.
   */
  compact?: boolean;
}

const segmentBtn = (active: boolean) =>
  `px-2.5 py-1 text-[11px] font-semibold rounded-md transition-colors ${
    active
      ? 'bg-orange-500/15 text-orange-600 dark:text-orange-400 border border-orange-400/50'
      : 'text-slate-500 dark:text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 border border-transparent'
  }`;

const IdeTopBar: React.FC<IdeTopBarProps> = ({
  projectName,
  jobId,
  connected,
  provider,
  onProviderChange,
  cmTool,
  onOpenCmSettings,
  modelName,
  compact = false,
}) => {
  const activeCm = (cmTool || 'none').toLowerCase();
  return (
    <div
      className="flex items-center gap-3 px-4 h-12 shrink-0 border-b border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/85 select-none"
      data-testid="ide-topbar"
    >
      {/* brand + session */}
      <div className="flex items-center gap-2 min-w-0">
        <span className="w-2.5 h-2.5 rounded-sm bg-orange-500 shrink-0" aria-hidden="true" />
        <span className="text-[11px] font-bold tracking-widest text-slate-700 dark:text-slate-200">
          GENERATOR
        </span>
        {projectName && (
          <span className="hidden md:inline-flex items-center gap-1.5 ml-2 px-2 py-0.5 rounded-full border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/60 text-[11px] font-medium text-slate-600 dark:text-slate-300 truncate max-w-[220px]">
            <span className="truncate">{projectName}</span>
            {jobId && <span className="text-slate-400 dark:text-slate-500 font-mono">· {jobId.slice(0, 8)}</span>}
            <span
              className={`inline-flex items-center gap-1 ${connected ? 'text-emerald-600 dark:text-emerald-400' : 'text-slate-400 dark:text-slate-500'}`}
              data-testid="ide-ws-state"
            >
              <span className={`w-1.5 h-1.5 rounded-full ${connected ? 'bg-emerald-500' : 'bg-slate-400'}`} aria-hidden="true" />
              {connected ? 'connected' : 'offline'}
            </span>
          </span>
        )}
      </div>

      <div className="flex-1" />

      {/* CLOUD segment — full mode only (narrow columns use compact) */}
      {!compact && (
        <div className="hidden lg:flex items-center gap-1.5" data-testid="ide-cloud-seg" role="group" aria-label="Cloud provider">
          <span className="text-[10px] font-bold tracking-wider text-slate-400 dark:text-slate-500">CLOUD</span>
          {IDE_CLOUD_OPTIONS.map((opt) => (
            <button
              key={opt}
              type="button"
              aria-pressed={(provider || '').toUpperCase() === opt}
              className={segmentBtn((provider || '').toUpperCase() === opt)}
              onClick={() => onProviderChange?.(opt)}
              data-testid={`ide-cloud-${opt.toLowerCase()}`}
            >
              {opt}
            </button>
          ))}
        </div>
      )}

      {/* CONFIG segment — full mode only */}
      {!compact && (
        <div className="hidden lg:flex items-center gap-1.5" data-testid="ide-cm-seg" role="group" aria-label="Configuration tool">
          <span className="text-[10px] font-bold tracking-wider text-slate-400 dark:text-slate-500">CONFIG</span>
          {IDE_CM_OPTIONS.map((opt) => (
            <button
              key={opt}
              type="button"
              aria-pressed={activeCm === opt}
              className={`${segmentBtn(activeCm === opt)} capitalize`}
              onClick={() => onOpenCmSettings?.()}
              data-testid={`ide-cm-${opt}`}
            >
              {opt === 'none' ? 'None' : opt}
            </button>
          ))}
        </div>
      )}

      {/* model chip — full mode only */}
      {!compact && modelName && (
        <span
          className="hidden xl:inline-flex items-center gap-1.5 px-2 py-1 rounded-md border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/60 text-[11px] font-mono text-slate-500 dark:text-slate-400 max-w-[180px]"
          data-testid="ide-model-chip"
          title={modelName}
        >
          <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 shrink-0" aria-hidden="true" />
          <span className="truncate">{modelName}</span>
        </span>
      )}

      <ThemeToggle />
    </div>
  );
};

export default IdeTopBar;