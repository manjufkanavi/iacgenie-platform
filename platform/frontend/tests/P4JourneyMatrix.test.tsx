// SPDX-License-Identifier: MPL-2.0
/**
 * Card P4 QA/regression (t_6a0e0d11): the composite/CM journey matrix.
 *
 * Fences the three journeys the security-stage campaign (P0-P3) must not have
 * broken on the frontend rail:
 *   - AWS + Ansible  : full journey - six infra stages (security BETWEEN
 *                      validate and plan) plus a labelled CM track;
 *   - Azure + None   : single rail - no CM row, no 'cm:' pseudo-stages on the
 *                      infra stage order;
 *   - GCP + Chef     : CM track rendered with a tool-aware title; look modes
 *                      stay an InsSpec preflight lane (wording audit lives in
 *                      docs/P4-COMPOSITE-REGRESSION.md).
 *
 * The stage-order/gate-reason describe pins computeEligibility's exact gate
 * strings so a UI copy edit or a re-ordered prerequisite chain fails here
 * first. CORRECTION vs the card brief: STAGE_ORDER itself is module-private
 * in hooks/useTofuStages.ts (not exported), so its order is pinned through
 * the key order of computeEligibility's returned gates (built by iterating
 * STAGE_ORDER) plus the exported LABELS map.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import PipelineGraph from '../ui/PipelineGraph';
import type { PipelineGraphProps } from '../ui/PipelineGraph';
import type { TofuStage } from '../ui/TofuWorkflowStatusBar';
import { LABELS, computeEligibility } from '../hooks/useTofuStages';
import type { PlanApprovalState, TofuUiStageId } from '../hooks/useTofuStages';
import {
  isCompositeSpec,
  parseSpecObject,
  primaryCmTool,
  splitComponents,
} from '../pipeline/compositeSpec';

const IDS = ['format', 'init', 'validate', 'security', 'plan', 'apply'] as const;

const makeStages = (): TofuStage[] =>
  IDS.map((id) => ({ id, label: LABELS[id], status: 'idle' }));

const makeProps = (over: Partial<PipelineGraphProps> = {}): PipelineGraphProps => ({
  stages: makeStages(),
  isExecuting: false,
  onRunWorkflow: vi.fn(),
  onRunStage: vi.fn(),
  onFixWithAi: vi.fn(),
  ...over,
});

const NO_RUNNING = new Set<TofuUiStageId>();

// ---------------------------------------------------------------------------
// 1. Composite spec semantics (pure, no DOM)
// ---------------------------------------------------------------------------

describe('journey matrix — composite spec semantics', () => {
  it('AWS+Ansible: opentofu + ansible components form a composite journey', () => {
    const parsed = parseSpecObject({
      components: [
        { id: 'infra', tool: 'opentofu', resources: ['aws_s3_bucket.web'] },
        { id: 'cfg', tool: 'ansible', intent: 'harden web servers' },
      ],
    });
    expect(parsed).not.toBeNull();
    expect(isCompositeSpec(parsed)).toBe(true);
    const lanes = splitComponents(parsed);
    expect(lanes.infra).toHaveLength(1);
    expect(lanes.cm).toHaveLength(1);
    expect(primaryCmTool(parsed)).toBe('ansible');
  });

  it('Azure+None: opentofu-only components are NOT composite - CM lane empty', () => {
    const parsed = parseSpecObject({
      components: [{ id: 'infra', tool: 'opentofu', resources: ['azurerm_resource_group.rg'] }],
    });
    expect(isCompositeSpec(parsed)).toBe(false);
    const lanes = splitComponents(parsed);
    expect(lanes.cm).toHaveLength(0);
    expect(primaryCmTool(parsed)).toBeNull();
  });

  it('GCP+Chef: chef component resolves as the primary CM tool', () => {
    const parsed = parseSpecObject({
      components: [
        { id: 'infra', tool: 'opentofu', resources: ['google_storage_bucket.b'] },
        { id: 'cfg', tool: 'chef', intent: 'preflight profiles' },
      ],
    });
    expect(isCompositeSpec(parsed)).toBe(true);
    expect(primaryCmTool(parsed)).toBe('chef');
  });

  it('Legacy flat payload (no components array): single rail, no CM tool', () => {
    const parsed = parseSpecObject({ provider: 'aws', resources: ['aws_s3_bucket.web'] });
    expect(isCompositeSpec(parsed)).toBe(false);
    expect(primaryCmTool(parsed)).toBeNull();
    expect(splitComponents(parsed).cm).toHaveLength(0);
  });
});

// ---------------------------------------------------------------------------
// 2. Stage order + gate reasons (computeEligibility)
// ---------------------------------------------------------------------------

describe('journey matrix — stage order and gate reasons (computeEligibility)', () => {
  it('stage order is the six infra stages; security sits between validate and plan; no cm: keys', () => {
    // computeEligibility builds its Record by iterating the module-private
    // STAGE_ORDER, so the returned key order IS the stage order.
    const gates = computeEligibility({}, NO_RUNNING, true, true);
    expect(Object.keys(gates)).toEqual([...IDS]);
    for (const key of Object.keys(gates)) {
      expect(key.startsWith('cm:')).toBe(false); // CM pseudo-stages are a SEPARATE lane
    }
    const order = Object.keys(gates);
    expect(order.indexOf('validate')).toBeLessThan(order.indexOf('security'));
    expect(order.indexOf('security')).toBeLessThan(order.indexOf('plan'));
    // Exact labels the gate reasons interpolate.
    expect(LABELS.security).toBe('Security');
    expect(LABELS.plan).toBe('Plan');
  });

  it('fresh session: only Format enabled; the rest gated with exact reason strings', () => {
    const gates = computeEligibility({}, NO_RUNNING, true, true);
    expect(gates.format).toEqual({ enabled: true });
    expect(gates.init).toEqual({ enabled: false, reason: 'Requires Format to succeed first' });
    expect(gates.validate).toEqual({
      enabled: false,
      reason: 'Requires Init to succeed first',
    });
    expect(gates.security).toEqual({
      enabled: false,
      reason: 'Requires Validate to succeed first',
    });
    expect(gates.plan).toEqual({
      enabled: false,
      reason: 'Requires Security to succeed first',
    });
    expect(gates.apply).toEqual({
      enabled: false,
      reason: 'Requires Plan to succeed first',
    });
  });

  it('after format+init+validate: security unlocks; plan still gated behind security', () => {
    const gates = computeEligibility(
      { format: 'success', init: 'success', validate: 'success' },
      NO_RUNNING,
      true,
      true
    );
    expect(gates.security.enabled).toBe(true);
    expect(gates.plan).toEqual({ enabled: false, reason: 'Requires Security to succeed first' });
    expect(gates.apply).toEqual({ enabled: false, reason: 'Requires Plan to succeed first' });
  });

  it('after security success: plan unlocks; apply stays gated behind plan', () => {
    const gates = computeEligibility(
      { format: 'success', init: 'success', validate: 'success', security: 'success' },
      NO_RUNNING,
      true,
      true
    );
    expect(gates.plan.enabled).toBe(true);
    expect(gates.apply).toEqual({ enabled: false, reason: 'Requires Plan to succeed first' });
  });

  it('planApproval folds into the Apply gate exactly once plan succeeded', () => {
    const base = {
      format: 'success' as const,
      init: 'success' as const,
      validate: 'success' as const,
      security: 'success' as const,
      plan: 'success' as const,
    };
    const variants: Array<[PlanApprovalState, { enabled: boolean; reason?: string }]> = [
      [{ hasPlan: false, approved: false }, { enabled: false, reason: 'Run Plan to produce a reviewable plan' }],
      [{ hasPlan: true, approved: false }, { enabled: false, reason: 'Approve the plan before applying' }],
      [{ hasPlan: true, approved: true }, { enabled: true }],
    ];
    for (const [approval, expected] of variants) {
      const gates = computeEligibility(base, NO_RUNNING, true, true, approval);
      expect(gates.apply).toEqual(expected);
    }
  });

  it('running / no-session / no-token states override everything', () => {
    const running = computeEligibility({}, new Set<TofuUiStageId>(['security']), true, true);
    expect(running.security).toEqual({ enabled: false, reason: 'Currently running' });

    const noSession = computeEligibility({}, NO_RUNNING, false, true);
    for (const id of IDS) {
      expect(noSession[id]).toEqual({ enabled: false, reason: 'No workspace session connected' });
    }

    const noToken = computeEligibility({}, NO_RUNNING, true, false);
    for (const id of IDS) {
      expect(noToken[id]).toEqual({ enabled: false, reason: 'Sign in required' });
    }
  });
});

// ---------------------------------------------------------------------------
// 3. PipelineGraph rails
// ---------------------------------------------------------------------------

describe('journey matrix — PipelineGraph rails', () => {
  it('Azure+None: no cmStages prop -> single rail, no CM row', () => {
    render(<PipelineGraph {...makeProps()} />);
    expect(screen.queryByTestId('pipeline-cm-track')).toBeNull();
  });

  it('GCP+Chef: CM track renders with tool-aware title and fires onRunCmStage', () => {
    const onRunCmStage = vi.fn();
    render(
      <PipelineGraph
        {...makeProps({
          cmStages: [
            { id: 'configure', label: 'Configure', cmd: 'chef-client --once', status: 'idle' },
          ],
          cmTrackTitle: 'CONFIGURE · CHEF',
          cmTrackSub: 'chef inspec preflight track',
          onRunCmStage,
        })}
      />
    );
    const track = screen.getByTestId('pipeline-cm-track');
    expect(track).toBeInTheDocument();
    expect(screen.getByText('CONFIGURE · CHEF')).toBeInTheDocument();
    expect(screen.getByText('chef inspec preflight track')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('pipeline-cm-node-configure'));
    expect(onRunCmStage).toHaveBeenCalledWith('configure');
  });

  it('AWS+Ansible: six infra stage nodes render in order alongside the CM track', () => {
    render(
      <PipelineGraph
        {...makeProps({
          cmStages: [
            {
              id: 'configure',
              label: 'Configure',
              cmd: 'ansible-playbook site.yml -i inventory.ini',
              status: 'idle',
            },
          ],
          cmTrackTitle: 'CONFIGURE · ANSIBLE',
        })}
      />
    );
    expect(screen.getByTestId('pipeline-cm-track')).toBeInTheDocument();
    expect(screen.getByText('CONFIGURE · ANSIBLE')).toBeInTheDocument();
    // The six infra stage nodes exist in STAGE_ORDER (testids mirror the order).
    const ordered = IDS.map((id) => screen.getByTestId(`pipeline-node-${id}`));
    const following = Node.DOCUMENT_POSITION_FOLLOWING;
    for (let i = 0; i < ordered.length - 1; i += 1) {
      expect(ordered[i].compareDocumentPosition(ordered[i + 1]) & following).toBeTruthy();
    }
  });
});
