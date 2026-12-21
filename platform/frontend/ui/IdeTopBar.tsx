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
 * T4 (t_08b102d0): both segments are REAL SELECTORS. When `projectId` is
 * supplied the elections WRITE THROUGH to the project row
 * (PUT /api/projects carries cloud_provider / cm_tool) with an optimistic
 * flip + revert-on-failure + toast — after T4 the project row is the source
 * of truth, so staging the choice locally would recreate the exact divergence
 * bug T4 fixes (topbar vs settings vs reload). When `projectId` is absent the
 * legacy callback props (onProviderChange / onOpenCmSettings) keep working for
 * presentational embeds. Per master plan §C.3, a CONFIG change during a LIVE
 * session asks for confirmation first: the election affects FUTURE runs only,
 * existing sessions keep their code.
 */
import React, { useState } from 'react';
import ThemeToggle from '../components/ThemeToggle';
import toast from 'react-hot-toast';
import { useAppStore } from '../store/useAppStore';
import { projectService } from '../services/projectService';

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
  /** T4: when present, CLOUD/CONFIG clicks persist through PUT /api/projects. */
  projectId?: string;
  /** T4: true while a run/session is live — CONFIG changes confirm first. */
  hasLiveSession?: boolean;
  /** Optional external handler for CM elections (skips the internal write). */
  onCmToolChange?: (tool: string) => void;
}

const segmentBtn = (active: boolean) =>
  `px-2.5 py-1 text-[11px] font-semibold rounded-md transition-colors ${
    active
      ? 'bg-orange-500/15 text-orange-600 dark:text-orange-400 border border-orange-400/50'
      : 'text-slate-500 dark:text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 border border-transparent'
  }`;

/** Pull a human message out of whatever the write threw (structured 422 bodies
 *  arrive pre-extracted by projectService; network failures are generic). */
const failureMessage = (error: unknown, fallback: string): string =>
  error instanceof Error && error.message ? error.message : fallback;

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
  projectId,
  hasLiveSession = false,
  onCmToolChange,
}) => {
  const activeCm = (cmTool || 'none').toLowerCase();
  const writeThrough = Boolean(projectId);

  // Optimistic UI: the flip lands instantly, then the write either confirms
  // (override clears; the parent re-renders from the persisted row) or fails
  // (override reverts to the previous value + toast tells the truth).
  const [cloudOverride, setCloudOverride] = useState<string | null>(null);
  const [cmOverride, setCmOverride] = useState<string | null>(null);
  /** CONFIG card clicked during a live session: awaiting confirm-or-cancel. */
  const [pendingCm, setPendingCm] = useState<string | null>(null);

  const activeProvider = cloudOverride ?? (provider || '');
  const activeCmShown = cmOverride ?? activeCm;

  const handleCloudClick = async (opt: (typeof IDE_CLOUD_OPTIONS)[number]) => {
    if (!writeThrough) {
      onProviderChange?.(opt);
      return;
    }
    const target = opt.toLowerCase();
    const previous = activeProvider;
    setCloudOverride(target); // optimistic flip
    try {
      // Store action writes through projectService.updateProject and seeds
      // generatorConfig.provider on success so the next run uses it.
      await useAppStore.getState().setProjectCloudProvider(projectId as string, target);
      setCloudOverride(null);
    } catch (error) {
      setCloudOverride(previous ? previous.toUpperCase() : null); // revert
      toast.error(failureMessage(error, 'Could not save the cloud provider.'));
    }
  };

  const applyCmTool = async (opt: string) => {
    if (opt === activeCm) return; // already elected — nothing to write
    if (!writeThrough) {
      if (onCmToolChange) {
        onCmToolChange(opt);
        return;
      }
      onOpenCmSettings?.();
      return;
    }
    const previous = activeCmShown;
    setCmOverride(opt); // optimistic flip
    try {
      const saved = await projectService.updateProject(projectId as string, { cm_tool: opt });
      // Keep the store truthful like CmSettingsPanel does, so the aria-pressed
      // state converges on the persisted row.
      const current = useAppStore.getState().currentProject;
      if (current && current.id === projectId) {
        useAppStore.getState().setProject({ ...current, ...(saved ?? {}), cm_tool: opt });
      }
      setCmOverride(null);
      toast.success(opt === 'none' ? 'Configuration management disabled.' : `Saved: ${opt}.`);
    } catch (error) {
      setCmOverride(previous); // revert
      toast.error(failureMessage(error, 'Could not save the configuration tool.'));
    }
  };

  const handleCmClick = (opt: string) => {
    if (writeThrough || onCmToolChange) {
      if (hasLiveSession && opt !== activeCmShown) {
        // Master plan §C.3: confirm before mutating the election mid-session.
        setPendingCm(opt);
        return;
      }
      void applyCmTool(opt);
      return;
    }
    onOpenCmSettings?.();
  };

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
              aria-pressed={activeProvider.toUpperCase() === opt}
              className={segmentBtn(activeProvider.toUpperCase() === opt)}
              onClick={() => void handleCloudClick(opt)}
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
              aria-pressed={activeCmShown === opt}
              className={`${segmentBtn(activeCmShown === opt)} capitalize`}
              onClick={() => handleCmClick(opt)}
              data-testid={`ide-cm-${opt}`}
            >
              {opt === 'none' ? 'None' : opt}
            </button>
          ))}
          {pendingCm && (
            <span
              className="inline-flex items-center gap-2 pl-2 text-[10px] text-amber-700 dark:text-amber-300"
              data-testid="ide-cm-live-confirm"
            >
              <span>Affects future runs only — switch to {pendingCm}?</span>
              <button
                type="button"
                className="font-semibold underline"
                data-testid="ide-cm-confirm"
                onClick={() => {
                  const opt = pendingCm;
                  setPendingCm(null);
                  void applyCmTool(opt);
                }}
              >
                Confirm
              </button>
              <button
                type="button"
                className="font-semibold"
                data-testid="ide-cm-cancel"
                onClick={() => setPendingCm(null)}
              >
                Cancel
              </button>
            </span>
          )}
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
