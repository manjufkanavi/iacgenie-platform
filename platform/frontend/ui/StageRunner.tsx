// SPDX-License-Identifier: MPL-2.0
/**
 * StageRunner — tool-aware stage tracks (card T2).
 *
 * Renders one horizontal stage track per active tool (infra OpenTofu always,
 * plus a CM track when the project elects ansible/chef/puppet). Purely
 * props-driven; the panel owns truth via useStageRuns.
 *
 * Click contract mirrors PipelineGraph EXACTLY (P3a semantics):
 *   failed chip        → toggles inline detail (error log + Fix-with-AI)
 *   eligible idle chip → discrete run via onRunStage
 *   locked chip → runs its first actionable unmet prerequisite via onRunStage;
 *   running/unavailable chip → deliberate no-op. Reason shown inline (.sr-chip-reason)
 *   plus tooltip (belt-and-braces).
 * `requiresApproval` nodes route through the panel's confirm modals —
 * StageRunner never bypasses them.
 */
import React, { useEffect, useState } from 'react';
import { AlertTriangle, Ban, Check, Lock, Play, Sparkles, X } from 'lucide-react';
import type { ToolId, StageDef } from '../constants/stagePipelines';
import type { ToolRunState } from '../hooks/useStageRuns';
import './StageRunner.css';

export interface StageTrack {
  tool: ToolId;
  title: string;
  subtitle?: string;
  stages: StageDef[];
}

export interface StageRunnerProps {
  /** From resolvePipeline(project.cmTool). */
  tracks: StageTrack[];
  /** Keyed by tool, from useStageRuns. */
  runs: Record<string, ToolRunState>;
  isExecuting: boolean;
  /** "Run full pipeline". */
  onRunPipeline: (tool: ToolId) => void;
  onCancel?: () => void;
  /** Panel guards apply/deploy behind the confirm modal. */
  onRunStage?: (tool: ToolId, stageId: string) => void;
  onFixWithAi: (tool: ToolId, stageId: string, errorLog: string) => void;
  /**
   * T8: secondary "Open in chat" escape hatch (chat pre-fill retained behind a
   * ghost button). Rendered only when provided — the primary "Fix with AI"
   * drives the bounded stage-fix review loop via the panel.
   */
  onFixWithAiChat?: (tool: ToolId, stageId: string, errorLog: string) => void;
  runDisabled?: boolean;
  runTooltip?: string;
  repairChip?: { tool: ToolId; stageId: string; attempt: number; maxAttempts: number } | null;
  /** SIM watermark passed through (panel owns copy). */
  applySimulatedBadge?: React.ReactNode;
  securityOutcome?: { verdict: string; findings: unknown[] } | null;
}

const STATUS_WORD: Record<'idle' | 'running' | 'success' | 'failed', string> = {
  idle: 'Ready',
  running: 'Running…',
  success: 'Passed',
  failed: 'Failed',
};

/** Plan-type stages render the +N ~M −D delta chips from server artifacts. */
const isPlanType = (def: StageDef): boolean => def.id === 'plan';

const StageRunner: React.FC<StageRunnerProps> = ({
  tracks,
  runs,
  isExecuting,
  onRunPipeline,
  onCancel,
  onRunStage,
  onFixWithAi,
  onFixWithAiChat,
  runDisabled,
  runTooltip,
  repairChip,
  applySimulatedBadge,
  securityOutcome,
}) => {
  const [openKeys, setOpenKeys] = useState<Record<string, boolean>>({});
  const [tick, setTick] = useState(0);
  // Wall-clock anchors for live per-chip timers while a chip is running.
  const [startAnchors, setStartAnchors] = useState<Record<string, number>>({});

  // Live 100ms tick while ANY track executes (PipelineGraph :126–131 pattern).
  useEffect(() => {
    if (!isExecuting) return undefined;
    const timer = window.setInterval(() => setTick((n) => n + 1), 100);
    return () => window.clearInterval(timer);
  }, [isExecuting]);

  // Anchor the rising edge of each chip entering 'running'.
  useEffect(() => {
    setStartAnchors((prev) => {
      let next = prev;
      let changed = false;
      for (const track of tracks) {
        const state = runs[track.tool];
        if (!state) continue;
        for (const stage of state.stages) {
          const key = `${track.tool}:${stage.id}`;
          if (stage.status === 'running' && !next[key]) {
            next = { ...next, [key]: Date.now() };
            changed = true;
          }
          if (stage.status !== 'running' && next[key]) {
            next = { ...next, [key]: undefined as unknown as number };
            delete next[key];
            changed = true;
          }
        }
      }
      return changed ? next : prev;
    });
  }, [runs, tick, tracks]);

  const toggleOpen = (key: string) =>
    setOpenKeys((prev) => ({ ...prev, [key]: !prev[key] }));

  const renderTimer = (tool: ToolId, def: StageDef, state: ToolRunState | undefined) => {
    const stage = state?.stages.find((s) => s.id === def.id);
    if (!stage) return null;
    if (stage.status === 'running') {
      const anchor = startAnchors[`${tool}:${def.id}`] ?? Date.now();
      const elapsed = Date.now() - anchor;
      return (
        <span className="sr-timer" data-testid={`stagerunner-timer-${tool}-${def.id}`}>
          {(elapsed / 1000).toFixed(1)}s
        </span>
      );
    }
    if (typeof stage.durationMs === 'number' && Number.isFinite(stage.durationMs)) {
      return (
        <span className="sr-timer" data-testid={`stagerunner-timer-${tool}-${def.id}`}>
          {stage.durationMs} ms
        </span>
      );
    }
    return null;
  };

  const renderDelta = (tool: ToolId, def: StageDef, state: ToolRunState | undefined) => {
    if (!isPlanType(def)) return null;
    const artifacts = state?.lastResults[def.id]?.artifacts;
    const add = artifacts?.planned_add;
    const change = artifacts?.planned_change;
    const destroy = artifacts?.planned_destroy;
    if (
      typeof add !== 'number' ||
      typeof change !== 'number' ||
      typeof destroy !== 'number'
    ) {
      return null;
    }
    return (
      <span
        className="sr-delta"
        data-testid={`stagerunner-delta-${tool}-${def.id}`}
        title={`${add} to add, ${change} to change, ${destroy} to destroy`}
      >
        <span className="sr-delta-add">+{add}</span>
        <span className="sr-delta-change">~{change}</span>
        <span className="sr-delta-destroy">−{destroy}</span>
      </span>
    );
  };

  const renderChip = (track: StageTrack, def: StageDef) => {
    const tool = track.tool;
    const state = runs[tool];
    const stage = state?.stages.find((s) => s.id === def.id);
    const status = stage?.status ?? 'idle';
    const gate = state?.eligibility[def.id];
    const unavailable = def.availability === 'unavailable';
    const blocked = Boolean(gate && !gate.enabled && status !== 'failed');
    const locked = Boolean(
      gate && !gate.enabled && status !== 'failed' && status !== 'running' && !unavailable
    );
    // T4: computed ONCE, shared by the click handler and the inline reason block.
    const unmetPrereqs = def.prerequisites.filter((pid) => {
      const p = state?.stages.find((s) => s.id === pid);
      return !p || p.status !== 'success';
    });
    // A prereq missing from track.stages counts as actionable.
    const actionableUnmet = unmetPrereqs.find(
      (pid) => track.stages.find((d) => d.id === pid)?.availability !== 'unavailable'
    );
    const blockedByUnavailableOnly = locked && unmetPrereqs.length > 0 && !actionableUnmet;
    const open = Boolean(openKeys[`${tool}:${def.id}`]);
    const clickable = !blocked && !unavailable && status !== 'running';

    const showSecurityBadge =
      def.id === 'security' &&
      securityOutcome?.verdict === 'fail' &&
      securityOutcome.findings.length > 0;
    const showSimTag =
      Boolean(def.simFlag) && Boolean(applySimulatedBadge) && status === 'success';

    // Verbatim reasons: gate reason (locked) or availabilityNote (unavailable).
    const tipText = unavailable
      ? `${def.label} is unavailable — ${def.availabilityNote ?? 'no note reported'}`
      : locked
      ? `${def.label} is locked — ${gate?.reason ?? 'Prerequisite not met'}`
      : `${def.label} — ${def.cmd}`;

    const handleChipClick = () => {
      if (status === 'failed') {
        toggleOpen(`${tool}:${def.id}`);
        return;
      }
      if (unavailable || status === 'running') return; // deliberate no-op
      if (!isExecuting && onRunStage && gate?.enabled) {
        onRunStage(tool, def.id);
      }
      if (locked) {
        if (actionableUnmet && onRunStage && !isExecuting) onRunStage(tool, actionableUnmet);
        return;
      }
    };

    return (
      <div
        key={def.id}
        className={`sr-chip sr-chip--${unavailable ? 'unavailable' : status}${
          open ? ' sr-chip--open' : ''
        }`}
        data-testid={`stagerunner-chip-${tool}-${def.id}`}
        data-status={unavailable && status === 'idle' ? 'unavailable' : status}
        onClick={handleChipClick}
        title={tipText}
      >
        <div
          className={`sr-chip-card ${clickable ? 'cursor-pointer' : 'cursor-not-allowed'}`}
        >
          {showSecurityBadge ? (
            <span className="sr-corner sr-badge-count" data-testid={`stagerunner-security-badge-${tool}`}>
              {securityOutcome!.findings.length}
            </span>
          ) : showSimTag ? (
            <span className="sr-corner" data-testid={`stagerunner-sim-${tool}-${def.id}`}>
              {applySimulatedBadge}
            </span>
          ) : unavailable ? (
            <span className="sr-corner sr-unavailable-mark" data-testid={`stagerunner-unavailable-${tool}-${def.id}`} aria-hidden="true">
              <Ban size={10} />
            </span>
          ) : locked ? (
            <span className="sr-corner sr-lock" data-testid={`stagerunner-lock-${tool}-${def.id}`} aria-hidden="true">
              <Lock size={10} />
            </span>
          ) : null}

          <div className="sr-chip-icon">
            <span data-status-icon={status}>
              {status === 'idle' && !unavailable && <span className="sr-glyph">{def.glyph}</span>}
              {status === 'idle' && unavailable && (
                <span className="sr-glyph sr-glyph--muted">{def.glyph}</span>
              )}
              {status === 'running' && <span className="sr-spin" aria-hidden="true" />}
              {status === 'success' && (
                <span className="sr-icon-bubble sr-icon-bubble--ok bg-emerald-500">
                  <Check size={12} />
                </span>
              )}
              {status === 'failed' && (
                <span className="sr-icon-bubble sr-icon-bubble--bad bg-red-500">
                  <X size={12} />
                </span>
              )}
            </span>
          </div>
          <div className="sr-chip-name">{def.label}</div>
          <div className="sr-chip-cmd">{def.cmd}</div>
          <div className="sr-chip-detail">{def.detail}</div>
          <div className="sr-chip-status">
            <span className="sr-status-dot" aria-hidden="true" />
            <span>
              {unavailable ? 'Unavailable' : locked ? 'Locked' : STATUS_WORD[status]}
            </span>
          </div>
          {(locked || unavailable) && (
            <div className="sr-chip-reason" data-testid={`stagerunner-reason-${tool}-${def.id}`}>
              {unavailable
                ? (def.availabilityNote ?? 'Unavailable')
                : blockedByUnavailableOnly
                ? 'Prerequisite unavailable — cannot run yet'
                : (gate?.reason ?? 'Prerequisite not met')}
            </div>
          )}
          {renderTimer(tool, def, state)}
          {renderDelta(tool, def, state)}
          {repairChip && repairChip.tool === tool && repairChip.stageId === def.id && (
            <span className="sr-repair-chip">
              <Sparkles size={10} />
              AI repairing · {repairChip.attempt}/{repairChip.maxAttempts}
            </span>
          )}
        </div>

        {status === 'failed' && open && (
          <div className="sr-chip-inline" data-testid={`stagerunner-details-${tool}-${def.id}`}>
            <pre className="sr-error-log">{stage?.errorLog}</pre>
            <button
              type="button"
              className="sr-btn sr-btn--fix"
              data-testid={`stagerunner-fix-ai-${tool}-${def.id}`}
              onClick={(event) => {
                event.stopPropagation();
                onFixWithAi(tool, def.id, stage?.errorLog || '');
              }}
            >
              <Sparkles size={12} />
              Fix with AI
            </button>
            {onFixWithAiChat && (
              <button
                type="button"
                className="sr-btn"
                data-testid={`stagerunner-fix-chat-${tool}-${def.id}`}
                onClick={(event) => {
                  event.stopPropagation();
                  onFixWithAiChat(tool, def.id, stage?.errorLog || '');
                }}
              >
                Open in chat
              </button>
            )}
          </div>
        )}
      </div>
    );
  };

  const renderTrack = (track: StageTrack) => {
    const state = runs[track.tool];
    const total = track.stages.length;
    const passed = (state?.stages ?? []).filter((s) => s.status === 'success').length;
    const anyFailed = (state?.stages ?? []).some((s) => s.status === 'failed');

    return (
      <div className="sr-track" data-testid={`stagerunner-track-${track.tool}`}>
        <div className="sr-track-tag">
          <div className="sr-tt">{track.title}</div>
          {track.subtitle && <div className="sr-ts">{track.subtitle}</div>}
        </div>
        <div className="sr-progress">
          <div
            className={`sr-progress-fill${passed === total && total > 0 ? ' is-done' : ''}${
              anyFailed ? ' is-failed' : ''
            }`}
            data-testid={`stagerunner-progress-${track.tool}`}
            data-progress={`${passed}/${total}`}
            style={{ width: `${total > 0 ? (passed / total) * 100 : 0}%` }}
          />
        </div>
        <div className="sr-graph-scroll">
          <div className="sr-graph">{track.stages.map((def, index) => (
            <React.Fragment key={def.id}>
              {index > 0 && (
                <span className="sr-connector" aria-hidden="true">
                  →
                </span>
              )}
              {renderChip(track, def)}
            </React.Fragment>
          ))}</div>
        </div>
      </div>
    );
  };

  // Aggregate progress across all tracks.
  const allStages = tracks.flatMap((track) => runs[track.tool]?.stages ?? []);
  const aggregatePassed = allStages.filter((s) => s.status === 'success').length;
  const aggregateTotal = allStages.length;

  // First failure across tracks → banner (evolves pg-failstrip).
  const firstFailure = (() => {
    for (const track of tracks) {
      const state = runs[track.tool];
      if (!state) continue;
      const failed = state.stages.find((s) => s.status === 'failed');
      if (failed) {
        const def = track.stages.find((d) => d.id === failed.id);
        return { tool: track.tool, stage: failed, def };
      }
    }
    return null;
  })();

  return (
    <section className="stage-runner" data-testid="stage-runner">
      <header className="sr-head">
        <div className="sr-title">
          <span className="sr-pulse-dot" aria-hidden="true" />
          {isExecuting
            ? 'Running pipeline…'
            : firstFailure
            ? 'Pipeline stopped — error'
            : aggregateTotal > 0 && aggregatePassed === aggregateTotal
            ? 'Pipeline complete ✓'
            : 'Pipeline ready'}
        </div>
        <div className="sr-sub" data-testid="stagerunner-sub">
          {tracks.length > 1
            ? `${aggregatePassed}/${aggregateTotal} stages passed · configure`
            : `${aggregatePassed}/${aggregateTotal} stages passed`}
        </div>
      </header>

      {firstFailure && (
        <div className="sr-failstrip" data-testid="stagerunner-failure-strip">
          <h4 className="sr-fail-title">
            <AlertTriangle size={14} />
            {`Pipeline stopped at ${firstFailure.def?.label ?? firstFailure.stage.id}`}
          </h4>
          <pre className="sr-fail-log">{firstFailure.stage.errorLog}</pre>
          <button
            type="button"
            className="sr-btn sr-btn--fix"
            data-testid="stagerunner-failure-fix-ai"
            onClick={() =>
              onFixWithAi(firstFailure.tool, firstFailure.stage.id, firstFailure.stage.errorLog || '')
            }
          >
            <Sparkles size={13} />
            Fix with AI
          </button>
          {onFixWithAiChat && (
            <button
              type="button"
              className="sr-btn"
              data-testid="stagerunner-failure-fix-chat"
              onClick={() =>
                onFixWithAiChat(firstFailure.tool, firstFailure.stage.id, firstFailure.stage.errorLog || '')
              }
            >
              Open in chat
            </button>
          )}
        </div>
      )}

      <div className="sr-tracks">{tracks.map(renderTrack)}</div>

      <div className="sr-actions" data-testid="stagerunner-actions">
        {isExecuting ? (
          <button
            type="button"
            className="sr-btn sr-btn--cancel"
            data-testid="stagerunner-cancel"
            onClick={() => onCancel?.()}
          >
            <X size={13} />
            Cancel Run
          </button>
        ) : (
          tracks.map((track) => {
            const state = runs[track.tool];
            const failed = (state?.stages ?? []).some((s) => s.status === 'failed');
            return (
              <button
                key={track.tool}
                type="button"
                className="sr-btn sr-btn--run"
                data-testid={`stagerunner-run-${track.tool}`}
                disabled={Boolean(runDisabled)}
                title={runTooltip ?? 'Run the full pipeline'}
                onClick={() => onRunPipeline(track.tool)}
              >
                <Play size={12} fill="currentColor" />
                {failed ? 'Re-run Checks' : 'Run full pipeline'}
              </button>
            );
          })
        )}
        <span className="sr-status-line" data-testid="stagerunner-status-line">
          Idle — click any stage chip to run just that stage, or run the full pipeline.
        </span>
      </div>
    </section>
  );
};

export default StageRunner;
