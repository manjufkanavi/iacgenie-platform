// SPDX-License-Identifier: MPL-2.0
/**
 * PipelineGraph — GitHub-Actions-style stage graph (P3a).
 *
 * Replaces the pinned TofuWorkflowStatusBar rail with a two-track visual:
 *   INFRA · OPENTOFU  →  (future) CONFIGURE · ANSIBLE (CM track, P4)
 *
 * Design notes:
 *  - Fully props-driven; no fetching, no global state. The panel owns truth.
 *  - Stage click semantics mirror the old rail EXACTLY: failed nodes toggle
 *    their inline detail, eligible idle nodes run discretely, blocked/running
 *    nodes are no-ops. Discrete Apply clicks stay guarded by the panel.
 *  - Colors live in CSS custom properties on `.pipeline-graph` so a later
 *    theming card can swap the dark palette without touching this file.
 *  - `cmStages` is a P4 placeholder: the CM track renders ONLY when it is
 *    non-empty. The panel does not supply it yet (infra-only is expected).
 */
import React, { useEffect, useState } from 'react';
import { AlertTriangle, Check, Play, Sparkles, X } from 'lucide-react';
import type { TofuStage } from './TofuWorkflowStatusBar';
import type { StageGate } from '../hooks/useTofuStages';
import './PipelineGraph.css';

export interface PipelineGraphProps {
  /** Infra stages, in execution order (6: format → apply). */
  stages: TofuStage[];
  /** Gate per stage id — disabled gates render the node locked. */
  eligibility?: Record<string, StageGate>;
  isExecuting: boolean;
  onRunWorkflow: () => void;
  onCancel?: () => void;
  /** Discrete stage-card click (the panel guards Apply behind a confirm modal). */
  onRunStage?: (stageId: string) => void;
  onFixWithAi: (stageId: string, errorLog: string) => void;
  runDisabled?: boolean;
  runTooltip?: string;
  repairChip?: { stageId: string; attempt: number; maxAttempts: number } | null;
  /** Rendered on the Apply node once apply has succeeded (SIM watermark). */
  applySimulatedBadge?: React.ReactNode;
  /** Findings-count badge on the Security node when the verdict is 'fail'. */
  securityOutcome?: { verdict: string; findings: unknown[] } | null;
  // ---- P4 placeholders — CM track renders ONLY when cmStages is non-empty ----
  cmStages?: Array<{
    id: string;
    label: string;
    cmd: string;
    status: 'idle' | 'running' | 'success' | 'failed';
    detail?: string;
  }>;
  /** e.g. 'CONFIGURE · ANSIBLE'. */
  cmTrackTitle?: string;
  cmTrackSub?: string;
  onRunCmStage?: (stageId: string) => void;
}

type CmStage = NonNullable<PipelineGraphProps['cmStages']>[number];

/** Exact strings from the approved visual mock (P3a). */
const STAGE_META: Record<string, { glyph: string; cmd: string; detail: string }> = {
  format: {
    glyph: '{ }',
    cmd: 'tofu fmt -recursive ./tofu',
    detail:
      'Deterministic formatter — no AI. Rewrites whitespace/alignment so the next stages diff cleanly.',
  },
  init: {
    glyph: '⤓',
    cmd: 'tofu init -backend=false',
    detail:
      'Resolves providers & modules into .terraform. Backend skipped — sandbox session holds state.',
  },
  validate: {
    glyph: '✓',
    cmd: 'tofu validate -json',
    detail: 'G1 syntax gate. Parses HCL + checks types/references. Errors map to exact editor lines.',
  },
  security: {
    glyph: '🛡',
    cmd: 'trivy config + checkov -d .',
    detail:
      'G2 shift-left gate. trivy config + checkov (+ conftest policies). Findings become Problems with Fix-with-AI.',
  },
  plan: {
    glyph: '▤',
    cmd: 'tofu plan -out=tfplan',
    detail: 'Produces a reviewable resource table bound to a sha256. Nothing changes yet.',
  },
  apply: {
    glyph: '⇪',
    cmd: 'tofu apply tfplan · floci-native',
    detail:
      'Deploys to Floci — SIMULATED provider. Never touches real cloud. Publishes tfstate outputs → CM inventory.',
  },
};

const STATUS_WORD: Record<TofuStage['status'], string> = {
  idle: 'Ready',
  running: 'Running…',
  success: 'Passed',
  failed: 'Failed',
};

const PipelineGraph: React.FC<PipelineGraphProps> = ({
  stages,
  eligibility,
  isExecuting,
  onRunWorkflow,
  onCancel,
  onRunStage,
  onFixWithAi,
  runDisabled,
  runTooltip,
  repairChip,
  applySimulatedBadge,
  securityOutcome,
  cmStages,
  cmTrackTitle,
  cmTrackSub,
  onRunCmStage,
}) => {
  const [openIds, setOpenIds] = useState<Record<string, boolean>>({});
  const [elapsedMs, setElapsedMs] = useState(0);

  // Elapsed-time chip: reset + tick on the rising edge of isExecuting, freeze
  // on the falling edge, clear on unmount.
  useEffect(() => {
    if (!isExecuting) return undefined;
    setElapsedMs(0);
    const timer = window.setInterval(() => setElapsedMs((ms) => ms + 100), 100);
    return () => window.clearInterval(timer);
  }, [isExecuting]);

  const failedStage = stages.find((s) => s.status === 'failed');
  const failedWithError = stages.find((s) => s.status === 'failed' && Boolean(s.errorLog));
  const passed = stages.filter((s) => s.status === 'success').length;
  const total = stages.length;
  const anyFailed = Boolean(failedStage);
  const cmActive = Boolean(cmStages && cmStages.length > 0);

  const titleState: 'running' | 'failed' | 'done' | 'ready' = isExecuting
    ? 'running'
    : anyFailed
    ? 'failed'
    : total > 0 && passed === total
    ? 'done'
    : 'ready';
  const titleText =
    titleState === 'running'
      ? 'Running pipeline…'
      : titleState === 'failed'
      ? 'Pipeline stopped — error'
      : titleState === 'done'
      ? 'Pipeline complete ✓'
      : 'Pipeline ready';

  const toggleOpen = (id: string) =>
    setOpenIds((prev) => ({ ...prev, [id]: !prev[id] }));

  /** Mirrors the old rail's click contract exactly. */
  const handleCardClick = (stage: TofuStage) => {
    if (stage.status === 'failed') {
      toggleOpen(stage.id);
      return;
    }
    if (!isExecuting && onRunStage && eligibility?.[stage.id]?.enabled) {
      onRunStage(stage.id);
    }
    // locked / running nodes: deliberate no-op.
  };

  const renderStatusIcon = (status: TofuStage['status'], glyph: string) => (
    <span data-status-icon={status}>
      {status === 'idle' && <span className="pg-glyph">{glyph}</span>}
      {status === 'running' && <span className="pg-spin" aria-hidden="true" />}
      {status === 'success' && (
        <span className="pg-icon-bubble bg-emerald-500">
          <Check size={12} />
        </span>
      )}
      {status === 'failed' && (
        <span className="pg-icon-bubble bg-red-500">
          <X size={12} />
        </span>
      )}
    </span>
  );

  const renderInfraNode = (stage: TofuStage) => {
    const meta = STAGE_META[stage.id] ?? { glyph: '●', cmd: '', detail: '' };
    const gate = eligibility?.[stage.id];
    const blocked = Boolean(gate && !gate.enabled && stage.status !== 'failed');
    const locked = Boolean(
      gate && !gate.enabled && stage.status !== 'failed' && stage.status !== 'running'
    );
    const visualState = locked ? 'locked' : stage.status;
    const open = Boolean(openIds[stage.id]);
    const clickable = !blocked;

    const showSecurityBadge =
      stage.id === 'security' &&
      securityOutcome?.verdict === 'fail' &&
      securityOutcome.findings.length > 0;
    const showSimTag =
      stage.id === 'apply' && Boolean(applySimulatedBadge) && stage.status === 'success';

    const gateTipText = `${stage.label} is locked — ${gate?.reason ?? 'Prerequisite not met'}`;

    return (
      <div
        key={stage.id}
        className={`pg-node pg-node--${visualState}${open ? ' pg-node--open' : ''}`}
        data-testid={`pipeline-node-${stage.id}`}
        data-status={stage.status}
      >
        <div
          className={`pg-node-card ${clickable ? 'cursor-pointer' : 'cursor-not-allowed'}`}
          onClick={() => handleCardClick(stage)}
          title={locked ? gateTipText : undefined}
        >
          {showSecurityBadge ? (
            <span className="pg-corner pg-badge-count" data-testid="pipeline-security-badge">
              {securityOutcome!.findings.length}
            </span>
          ) : showSimTag ? (
            <span className="pg-corner" data-testid="pipeline-sim-tag">
              {applySimulatedBadge}
            </span>
          ) : locked ? (
            <span className="pg-corner pg-lock" data-testid="pipeline-lock" aria-hidden="true">
              🔒
            </span>
          ) : null}

          <button
            type="button"
            className="pg-details-toggle"
            aria-label={`Step details for ${stage.label}`}
            data-testid={`pipeline-node-details-${stage.id}`}
            onClick={(event) => {
              event.stopPropagation();
              toggleOpen(stage.id);
            }}
          >
            ⋯
          </button>

          <div className="pg-node-icon">{renderStatusIcon(stage.status, meta.glyph)}</div>
          <div className="pg-node-name">{stage.label}</div>
          <div className="pg-node-cmd">{meta.cmd}</div>
          <div className="pg-node-status">
            <span className="pg-status-dot" aria-hidden="true" />
            <span>{locked ? 'Locked' : STATUS_WORD[stage.status]}</span>
          </div>

          {repairChip && repairChip.stageId === stage.id && (
            <span className="pg-repair-chip">
              <Sparkles size={10} />
              AI repairing · {repairChip.attempt}/{repairChip.maxAttempts}
            </span>
          )}

          {locked && (
            <span
              className="pg-gate-tip"
              role="tooltip"
              data-testid={`pipeline-gate-tip-${stage.id}`}
            >
              {gateTipText}
            </span>
          )}
        </div>

        {open && (
          <div className="pg-node-detail">
            <div className="det-cmd">
              <code>{meta.cmd}</code>
              <p>{meta.detail}</p>
            </div>
            {stage.status === 'failed' && stage.errorLog && (
              <>
                <pre className="det-error">{stage.errorLog}</pre>
                <button
                  type="button"
                  className="pg-btn pg-btn--fix"
                  data-testid={`pipeline-fix-ai-${stage.id}`}
                  onClick={() => onFixWithAi(stage.id, stage.errorLog || '')}
                >
                  <Sparkles size={12} />
                  Fix with AI
                </button>
              </>
            )}
          </div>
        )}
      </div>
    );
  };

  const renderCmNode = (cm: CmStage) => (
    <div
      key={cm.id}
      className={`pg-node pg-node--cm pg-node--${cm.status}`}
      data-testid={`pipeline-cm-node-${cm.id}`}
      data-status={cm.status}
      onClick={() => onRunCmStage?.(cm.id)}
    >
      <div className="pg-node-card pg-node-card--cm cursor-pointer">
        <div className="pg-node-icon">{renderStatusIcon(cm.status, '⚙')}</div>
        <div className="pg-node-name">{cm.label}</div>
        <div className="pg-node-cmd">{cm.cmd}</div>
        <div className="pg-node-status">
          <span className="pg-status-dot" aria-hidden="true" />
          <span>{STATUS_WORD[cm.status]}</span>
        </div>
        {cm.detail && <div className="pg-node-cmd">{cm.detail}</div>}
      </div>
    </div>
  );

  return (
    <section className="pipeline-graph" data-testid="pipeline-graph">
      <header className="pg-head">
        <div
          className={`pg-title${titleState === 'ready' ? '' : ` pg-title--${titleState}`}`}
        >
          <span className="pg-pulse-dot" aria-hidden="true" />
          {titleText}
        </div>
        <div className="pg-sub" data-testid="pipeline-sub">
          {cmActive ? `infra (${stages.length}) → configure` : `infra · ${stages.length} stages`}
        </div>
        <div className="pg-head-meta">
          <span className="pg-timer" data-testid="pipeline-timer">
            {(elapsedMs / 1000).toFixed(1)}s
          </span>
        </div>
      </header>

      <div className="pg-progress">
        <div
          className={`pg-progress-fill${passed === total && total > 0 ? ' is-done' : ''}${
            anyFailed ? ' is-failed' : ''
          }`}
          data-testid="pipeline-progress-fill"
          data-progress={`${passed}/${total}`}
          style={{ width: `${total > 0 ? (passed / total) * 100 : 0}%` }}
        />
      </div>

      <div className="pg-track">
        <div className="pg-track-tag">
          <div className="tt">INFRA · OPENTOFU</div>
          <div className="ts">provisioning track</div>
        </div>
        <div className="pg-graph-scroll">
          <div className="pg-graph">{stages.map(renderInfraNode)}</div>
        </div>
      </div>

      {cmActive && (
        <div className="pg-track pg-track--cm" data-testid="pipeline-cm-track">
          <div className="pg-cm-connector" aria-hidden="true">
            ↳
          </div>
          <div className="pg-track-tag">
            <div className="tt">{cmTrackTitle ?? 'CONFIGURE'}</div>
            <div className="ts">{cmTrackSub ?? 'configuration-management track'}</div>
          </div>
          <div className="pg-graph-scroll">
            <div className="pg-graph">{cmStages!.map(renderCmNode)}</div>
          </div>
        </div>
      )}

      {failedWithError && (
        <div className="pg-failstrip" data-testid="pipeline-failure-strip">
          <h4 className="pg-fail-title">
            <AlertTriangle size={14} />
            {`${failedWithError.label} Failed — OpenTofu reported errors`}
          </h4>
          <pre className="pg-fail-log">{failedWithError.errorLog}</pre>
          <button
            type="button"
            className="pg-btn pg-btn--fix"
            onClick={() => onFixWithAi(failedWithError.id, failedWithError.errorLog || '')}
          >
            <Sparkles size={13} />
            Fix with AI
          </button>
        </div>
      )}

      <div className="pg-actions" data-testid="pipeline-actions">
        {isExecuting ? (
          <button
            type="button"
            className="pg-btn pg-btn--cancel"
            data-testid="pipeline-cancel"
            onClick={() => onCancel?.()}
          >
            <X size={13} />
            Cancel Run
          </button>
        ) : (
          <button
            type="button"
            className="pg-btn pg-btn--run"
            data-testid="pipeline-run-all"
            disabled={Boolean(runDisabled)}
            title={runTooltip ?? 'Run the full pipeline'}
            onClick={() => onRunWorkflow()}
          >
            <Play size={12} fill="currentColor" />
            {failedStage ? 'Re-run Checks' : 'Run Pipeline'}
          </button>
        )}
        <span className="pg-status-line" data-testid="pipeline-status-line">
          Idle — click any stage card to run just that stage, or run the full pipeline.
        </span>
      </div>
    </section>
  );
};

export default PipelineGraph;
