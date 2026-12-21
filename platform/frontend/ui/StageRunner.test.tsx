// SPDX-License-Identifier: MPL-2.0
/**
 * StageRunner.test.tsx — ports the load-bearing PipelineGraph test cases (card T2).
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { ComponentProps } from 'react';
import StageRunner from './StageRunner';
import type { StageTrack } from './StageRunner';
import { STAGE_PIPELINES, getPipeline } from '../constants/stagePipelines';
import type { ToolId } from '../constants/stagePipelines';
import type { ToolRunState } from '../hooks/useStageRuns';
import type { TofuStageResult } from '../hooks/useTofuStages';

const CHEF_TEST_NOTE = STAGE_PIPELINES.chef.find((s) => s.id === 'test')!.availabilityNote!;

const mkState = (tool: ToolId, overrides: Partial<ToolRunState> = {}): ToolRunState => ({
  stages: STAGE_PIPELINES[tool].map((def) => ({ id: def.id, status: 'idle' as const })),
  eligibility: Object.fromEntries(
    STAGE_PIPELINES[tool].map((def) => [def.id, { enabled: true }])
  ),
  running: new Set<string>(),
  isExecuting: false,
  lastResults: {},
  diagnostics: {},
  ...overrides,
});

const withStatus = (
  tool: ToolId,
  statuses: Record<string, 'idle' | 'running' | 'success' | 'failed'>
): ToolRunState =>
  mkState(tool, {
    stages: STAGE_PIPELINES[tool].map((def) => ({
      id: def.id,
      status: statuses[def.id] ?? ('idle' as const),
    })),
  });

const infraTrack: StageTrack = {
  tool: 'opentofu',
  title: 'INFRA · OPENTOFU',
  subtitle: 'provisioning track',
  stages: getPipeline('opentofu'),
};

const chefTrack: StageTrack = {
  tool: 'chef',
  title: 'CONFIGURE · CHEF',
  subtitle: 'configuration-management track',
  stages: getPipeline('chef'),
};

const baseProps = (overrides: Partial<ComponentProps<typeof StageRunner>> = {}) => ({
  tracks: [infraTrack],
  runs: { opentofu: mkState('opentofu') },
  isExecuting: false,
  onRunPipeline: vi.fn(),
  onFixWithAi: vi.fn(),
  ...overrides,
});

afterEach(cleanup);

describe('StageRunner', () => {
  it('locked chip tooltip carries the gate reason verbatim', () => {
    const runs = {
      opentofu: mkState('opentofu', {
        stages: STAGE_PIPELINES.opentofu.map((def) => ({
          id: def.id,
          status: def.id === 'format' ? ('success' as const) : ('idle' as const),
        })),
        eligibility: {
          format: { enabled: true },
          init: { enabled: false, reason: 'Requires Format to succeed first' },
          validate: { enabled: false, reason: 'Requires Init to succeed first' },
          security: { enabled: false, reason: 'Requires Validate to succeed first' },
          plan: { enabled: false, reason: 'Requires Security to succeed first' },
          apply: { enabled: false, reason: 'Requires Plan to succeed first' },
        },
      }),
    };
    render(<StageRunner {...baseProps({ runs })} />);

    const chip = screen.getByTestId('stagerunner-chip-opentofu-init');
    expect(chip.getAttribute('title')).toContain('Requires Format to succeed first');
    expect(screen.getByTestId('stagerunner-lock-opentofu-init')).toBeDefined();
  });

  it('delta chips render +N ~M −D from mocked plan artifacts', () => {
    const runs = {
      opentofu: mkState('opentofu', {
        stages: STAGE_PIPELINES.opentofu.map((def) => ({
          id: def.id,
          status: def.id === 'plan' ? ('success' as const) : ('idle' as const),
        })),
        lastResults: {
          plan: {
            stage: 'plan',
            ok: true,
            duration_ms: 100,
            artifacts: { planned_add: 3, planned_change: 1, planned_destroy: 2 },
          } as TofuStageResult,
        },
      }),
    };
    render(<StageRunner {...baseProps({ runs })} />);

    const delta = screen.getByTestId('stagerunner-delta-opentofu-plan');
    expect(delta.textContent).toBe('+3~1−2');
  });

  it('SIM badge shows on the successful apply chip only', () => {
    const runs = {
      opentofu: withStatus('opentofu', { apply: 'success', plan: 'success' }),
    };
    render(
      <StageRunner
        {...baseProps({ runs, applySimulatedBadge: <span data-testid="sim-badge">SIM</span> })}
      />
    );

    expect(screen.getByTestId('stagerunner-sim-opentofu-apply')).toBeDefined();
    expect(screen.queryByTestId('stagerunner-sim-opentofu-plan')).toBeNull();
  });

  it('security chip carries the findings-count badge when verdict fails', () => {
    const runs = { opentofu: withStatus('opentofu', { security: 'success' }) };
    render(
      <StageRunner
        {...baseProps({
          runs,
          securityOutcome: { verdict: 'fail', findings: [{ id: 1 }, { id: 2 }] },
        })}
      />
    );
    expect(screen.getByTestId('stagerunner-security-badge-opentofu').textContent).toBe('2');
  });

  it('swaps Run-full for Cancel while executing, and Re-run Checks after failure', () => {
    const { rerender } = render(<StageRunner {...baseProps()} />);
    expect(screen.getByTestId('stagerunner-run-opentofu').textContent).toContain(
      'Run full pipeline'
    );
    expect(screen.queryByTestId('stagerunner-cancel')).toBeNull();

    rerender(<StageRunner {...baseProps({ isExecuting: true })} />);
    expect(screen.queryByTestId('stagerunner-run-opentofu')).toBeNull();
    expect(screen.getByTestId('stagerunner-cancel')).toBeDefined();

    rerender(
      <StageRunner {...baseProps({ runs: { opentofu: withStatus('opentofu', { validate: 'failed' }) } })} />
    );
    expect(screen.getByTestId('stagerunner-run-opentofu').textContent).toContain('Re-run Checks');
  });

  it('click contract: failed toggles detail, eligible idle runs discrete, locked runs prereq', () => {
    const onRunStage = vi.fn();
    const onFixWithAi = vi.fn();
    const runs = {
      opentofu: mkState('opentofu', {
        stages: STAGE_PIPELINES.opentofu.map((def) => ({
          id: def.id,
          status: def.id === 'validate' ? ('failed' as const) : ('idle' as const),
          ...(def.id === 'validate' ? { errorLog: 'boom: syntax error' } : {}),
        })),
        eligibility: {
          format: { enabled: true },
          init: { enabled: false, reason: 'Requires Format to succeed first' },
          validate: { enabled: false, reason: 'Currently running' },
          security: { enabled: true },
          plan: { enabled: true },
          apply: { enabled: true },
        },
      }),
    };
    render(<StageRunner {...baseProps({ runs, onRunStage, onFixWithAi })} />);

    // failed chip → toggles inline detail
    fireEvent.click(screen.getByTestId('stagerunner-chip-opentofu-validate'));
    expect(screen.getByTestId('stagerunner-details-opentofu-validate')).toBeDefined();
    fireEvent.click(screen.getByTestId('stagerunner-fix-ai-opentofu-validate'));
    expect(onFixWithAi).toHaveBeenCalledWith('opentofu', 'validate', 'boom: syntax error');

    // eligible idle chip → discrete run
    fireEvent.click(screen.getByTestId('stagerunner-chip-opentofu-format'));
    expect(onRunStage).toHaveBeenCalledWith('opentofu', 'format');

    // locked chip → runs its first actionable unmet prerequisite
    fireEvent.click(screen.getByTestId('stagerunner-chip-opentofu-init'));
    expect(onRunStage).toHaveBeenCalledWith('opentofu', 'format');
    expect(onRunStage).toHaveBeenCalledTimes(2);
  });

  it('failure banner names the stopped stage and offers Fix-with-AI', () => {
    const onFixWithAi = vi.fn();
    const runs = {
      opentofu: mkState('opentofu', {
        stages: STAGE_PIPELINES.opentofu.map((def) => ({
          id: def.id,
          status: def.id === 'init' ? ('failed' as const) : ('idle' as const),
          ...(def.id === 'init' ? { errorLog: 'provider resolution failed' } : {}),
        })),
      }),
    };
    render(<StageRunner {...baseProps({ runs, onFixWithAi })} />);

    const strip = screen.getByTestId('stagerunner-failure-strip');
    expect(strip.textContent).toContain('Pipeline stopped at Init');
    expect(strip.textContent).toContain('provider resolution failed');
    fireEvent.click(screen.getByTestId('stagerunner-failure-fix-ai'));
    expect(onFixWithAi).toHaveBeenCalledWith('opentofu', 'init', 'provider resolution failed');
  });

  it('chef track renders the test chip as unavailable-with-note, never clickable', () => {
    const onRunStage = vi.fn();
    const runs = {
      opentofu: mkState('opentofu'),
      chef: mkState('chef', {
        eligibility: {
          cookstyle: { enabled: true },
          test: { enabled: false, reason: CHEF_TEST_NOTE },
          converge: { enabled: false, reason: 'Requires Cookstyle to succeed first' },
        },
      }),
    };
    render(
      <StageRunner {...baseProps({ tracks: [infraTrack, chefTrack], runs, onRunStage })} />
    );

    const chip = screen.getByTestId('stagerunner-chip-chef-test');
    expect(chip.getAttribute('data-status')).toBe('unavailable');
    expect(chip.getAttribute('title')).toContain(CHEF_TEST_NOTE);
    expect(screen.getByTestId('stagerunner-unavailable-chef-test')).toBeDefined();

    fireEvent.click(chip);
    expect(onRunStage).not.toHaveBeenCalled();
  });

  it('locked chip renders an inline reason carrying the gate reason verbatim', () => {
    const runs = {
      opentofu: mkState('opentofu', {
        stages: STAGE_PIPELINES.opentofu.map((def) => ({
          id: def.id,
          status: def.id === 'format' ? ('success' as const) : ('idle' as const),
        })),
        eligibility: {
          format: { enabled: true },
          init: { enabled: false, reason: 'Requires Format to succeed first' },
          validate: { enabled: false, reason: 'Requires Init to succeed first' },
          security: { enabled: false, reason: 'Requires Validate to succeed first' },
          plan: { enabled: false, reason: 'Requires Security to succeed first' },
          apply: { enabled: false, reason: 'Requires Plan to succeed first' },
        },
      }),
    };
    render(<StageRunner {...baseProps({ runs })} />);

    const reason = screen.getByTestId('stagerunner-reason-opentofu-init');
    expect(reason.textContent).toContain('Requires Format to succeed first');
  });

  it('renders no emoji corner marks (Lock/Ban icons replace 🔒/⊘)', () => {
    const runs = {
      opentofu: mkState('opentofu', {
        stages: STAGE_PIPELINES.opentofu.map((def) => ({
          id: def.id,
          status: def.id === 'format' ? ('success' as const) : ('idle' as const),
        })),
        eligibility: {
          format: { enabled: true },
          init: { enabled: false, reason: 'Requires Format to succeed first' },
        },
      }),
      chef: mkState('chef'),
    };
    const { container } = render(
      <StageRunner {...baseProps({ tracks: [infraTrack, chefTrack], runs })} />
    );

    expect(container.textContent).not.toContain('🔒');
    expect(container.textContent).not.toContain('⊘');
  });

  it('locked chip whose prerequisite already succeeded does NOT call onRunStage', () => {
    const onRunStage = vi.fn();
    const runs = {
      opentofu: mkState('opentofu', {
        stages: STAGE_PIPELINES.opentofu.map((def) => ({
          id: def.id,
          status: def.id === 'format' ? ('success' as const) : ('idle' as const),
        })),
        eligibility: {
          format: { enabled: true },
          init: { enabled: false, reason: 'Requires Format to succeed first' },
        },
      }),
    };
    render(<StageRunner {...baseProps({ runs, onRunStage })} />);

    fireEvent.click(screen.getByTestId('stagerunner-chip-opentofu-init'));
    expect(onRunStage).not.toHaveBeenCalled();
  });

  it('locked chip with only-unavailable prereq stays silent and shows the special reason', () => {
    const onRunStage = vi.fn();
    const synthTrack: StageTrack = {
      tool: 'chef',
      title: 'SYNTH',
      stages: [
        { id: 'a', label: 'A', cmd: 'a', glyph: '▸', detail: '', tool: 'chef', runner: 'cm', prerequisites: [] },
        {
          id: 'b',
          label: 'B',
          cmd: 'b',
          glyph: '▸',
          detail: '',
          tool: 'chef',
          runner: 'cm',
          prerequisites: ['a'],
          availability: 'unavailable',
          availabilityNote: 'blocked image',
        },
        { id: 'c', label: 'C', cmd: 'c', glyph: '▸', detail: '', tool: 'chef', runner: 'cm', prerequisites: ['b'] },
      ],
    };
    const synthState: ToolRunState = {
      stages: [
        { id: 'a', status: 'idle' },
        { id: 'b', status: 'idle' },
        { id: 'c', status: 'idle' },
      ],
      eligibility: {
        a: { enabled: true },
        b: { enabled: false, reason: 'x' },
        c: { enabled: false, reason: 'Requires B to succeed first' },
      },
      running: new Set<string>(),
      isExecuting: false,
      lastResults: {},
      diagnostics: {},
    };
    render(
      <StageRunner
        {...baseProps({ tracks: [synthTrack], runs: { chef: synthState }, onRunStage })}
      />
    );

    fireEvent.click(screen.getByTestId('stagerunner-chip-chef-c'));
    expect(onRunStage).not.toHaveBeenCalled();
    expect(screen.getByTestId('stagerunner-reason-chef-c').textContent).toBe(
      'Prerequisite unavailable — cannot run yet'
    );
  });
});
