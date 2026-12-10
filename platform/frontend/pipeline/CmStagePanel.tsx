// SPDX-License-Identifier: MPL-2.0
import React, { useEffect, useMemo, useState } from 'react';
import Card from '../ui/Card';
import LogViewer from './LogViewer';
import PhaseStatusIndicator from './PhaseStatusIndicator';
import { usePipelineStore } from '../store/usePipelineStore';
import { cmService, type CmRun } from '../services/cmService';
import type { LogLevel, PipelinePhase } from '../types';

/**
 * Configure / Verify stage surface — EVOLUTION-PLAN F1.5.
 *
 * Mounts ALONGSIDE `CurrentPhasePanel` (never instead of it) whenever the
 * pipeline is in one of the two configuration-management phases. It reuses the
 * house primitives rather than reinventing them: `PhaseStatusIndicator` for the
 * header chip, `LogViewer` for the stream, and the same "recent runs" restraint
 * `CurrentPhasePanel` applies to its mini log console.
 *
 * FILTERING IS OPT-IN AND HONEST: the backend stamps `payload["stage"]` on every
 * frame it publishes from a CM stage (see `services/cm_stages.SessionEventBridge`),
 * so lines that CARRY a stage are filtered to this panel's stage. Lines without
 * one are shown - hiding unlabelled output would make the panel look quieter
 * than the run actually was.
 *
 * The footer reads the newest `cm_runs` row of the matching kind ONCE on mount:
 * a status/exit-code/error summary, not a second streaming channel.
 */

export type CmStage = Extract<PipelinePhase, 'configure' | 'verify'>;

interface CmStagePanelProps {
  stage: CmStage;
  /**
   * Project whose `cm_runs` history the footer summarises. Passed by the host
   * (PipelineDetailView already knows it); when absent the footer simply says
   * "No run recorded yet" instead of guessing an id.
   */
  projectId?: string;
}

const STAGE_CAPTION: Record<CmStage, string> = {
  configure: 'Converge — mutates targets',
  verify: 'Verify — look-only',
};

const STAGE_TITLE: Record<CmStage, string> = {
  configure: 'Configuration',
  verify: 'Verification',
};

/** Runner kinds behind each stage (cm_runs.kind). */
const STAGE_RUN_KIND: Record<CmStage, 'converge' | 'verify'> = {
  configure: 'converge',
  verify: 'verify',
};

interface StageLogEntry {
  timestamp: string;
  phase: PipelinePhase | string;
  message: string;
  level: LogLevel;
}

const CmStagePanel: React.FC<CmStagePanelProps> = ({ stage, projectId: projectIdProp }) => {
  const activePipeline = usePipelineStore((s) => s.activePipeline);
  const pipelineLogs = usePipelineStore((s) => s.pipelineLogs);
  const phaseHistory = usePipelineStore((s) => s.phaseHistory);

  // Defensive: store slices hydrated from WS frames can be undefined mid-mount.
  const safeLogs = Array.isArray(pipelineLogs) ? pipelineLogs : [];
  const safeHistory = Array.isArray(phaseHistory) ? phaseHistory : [];

  const [latestRun, setLatestRun] = useState<CmRun | null>(null);

  const projectId = projectIdProp || '';

  useEffect(() => {
    let cancelled = false;
    if (!projectId) return undefined;
    cmService
      .listRuns(projectId, 5)
      .then((runs) => {
        if (cancelled) return;
        const kind = STAGE_RUN_KIND[stage];
        setLatestRun(runs.find((run) => run.kind === kind) ?? null);
      })
      .catch(() => {
        // A missing history read must not spoil the live log stream.
        if (!cancelled) setLatestRun(null);
      });
    return () => {
      cancelled = true;
    };
  }, [projectId, stage]);

  const logs = useMemo<StageLogEntry[]>(() => {
    // Labelled-with-this-stage, PLUS everything unlabelled: hiding unattributed
    // output would make this panel look quieter than the run actually was.
    return safeLogs
      .filter((entry) => !entry.stage || entry.stage === stage)
      .map((entry) => ({
        timestamp: entry.timestamp,
        phase: stage,
        message: entry.message,
        level: entry.level,
      }));
  }, [safeLogs, stage]);

  const stageFinished = safeHistory.some(
    (entry) => entry.phase === stage && (entry.status === 'success' || entry.status === 'failed'),
  );
  const indicatorStatus =
    activePipeline?.status === 'failed' && activePipeline?.phase === stage
      ? 'failed'
      : stageFinished
        ? 'success'
        : activePipeline?.phase === stage
          ? 'running'
          : 'pending';

  return (
    <Card padding="lg" className="space-y-4" data-testid={`cm-stage-panel-${stage}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-3">
          <PhaseStatusIndicator phase={STAGE_TITLE[stage]} status={indicatorStatus} size="md" showLabel />
          <span className="text-xs text-gray-400 dark:text-gray-500" data-testid="cm-stage-caption">
            {STAGE_CAPTION[stage]}
          </span>
        </div>
      </div>

      <LogViewer logs={logs} autoScroll />

      <div
        className="flex flex-wrap items-center gap-3 border-t border-gray-700 dark:border-slate-700 pt-3 text-xs text-gray-400 dark:text-gray-500"
        data-testid="cm-stage-footer"
      >
        {!projectId ? (
          <span>No run recorded yet.</span>
        ) : !latestRun ? (
          <span>No {STAGE_RUN_KIND[stage]} run recorded yet.</span>
        ) : (
          <>
            <span data-testid="cm-stage-run-status">
              Latest {latestRun.kind}: <strong>{latestRun.status}</strong>
            </span>
            <span data-testid="cm-stage-run-exit">exit {latestRun.exit_code ?? '—'}</span>
            {latestRun.error && (
              <span className="text-red-400" data-testid="cm-stage-run-error">
                {latestRun.error}
              </span>
            )}
          </>
        )}
      </div>
    </Card>
  );
};

export default CmStagePanel;
