// SPDX-License-Identifier: MPL-2.0
/**
 * T4 — ScopedPipelinePanel: pipe-head scope + progress counter, one-button
 * actions row with the gate/default scope hint, console below, and the
 * trackNull quiet state (zero buttons).
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { getPipeline } from '../constants/stagePipelines';
import type { TrackState } from '../ui/workspace/trackModel';
import type { ConsoleLine } from '../ui/workspace/TrackConsole';
import ScopedPipelinePanel from '../ui/workspace/ScopedPipelinePanel';

const TOFU = getPipeline('opentofu');
const applyStage = TOFU.find((s) => s.id === 'apply')!;
const validateStage = TOFU.find((s) => s.id === 'validate')!;

const LINES: ConsoleLine[] = [
  { tag: 'sys', text: 'session attached' },
  { tag: 'tofu', text: '$ tofu validate -json', kind: 'cmd' },
];

const STATE: TrackState = { kind: 'action', stage: validateStage, gate: false };
const GATE_STATE: TrackState = { kind: 'action', stage: applyStage, gate: true };

const renderPanel = (overrides: Partial<React.ComponentProps<typeof ScopedPipelinePanel>> = {}) => {
  const props = {
    dirLabel: 'tofu/',
    progress: { done: 2, total: 6 },
    state: STATE,
    onAct: vi.fn(),
    consoleLines: LINES,
    stages: TOFU,
    ...overrides,
  };
  render(<ScopedPipelinePanel {...props} />);
  return props;
};

describe('ScopedPipelinePanel — pipe-head', () => {
  it('renders the panel with uppercase letterspaced scope and mono progress counter', () => {
    renderPanel();
    expect(screen.getByTestId('scoped-pipeline-panel')).toBeInTheDocument();
    const scope = screen.getByTestId('pipe-scope');
    expect(scope.textContent?.replace(/\s+/g, ' ')).toContain('PIPELINE · tofu/');
    expect(scope.className).toContain('uppercase');
    const progress = screen.getByTestId('pipe-progress');
    expect(progress.textContent).toBe('2 / 6 stages');
    expect(progress.style.fontFamily).toContain('monospace');
  });
});

describe('ScopedPipelinePanel — actions row', () => {
  it('embeds exactly one NextAction affordance and forwards onAct', async () => {
    const props = renderPanel();
    expect(screen.getAllByTestId('next-action-btn')).toHaveLength(1);
    expect(screen.queryByTestId('next-action-running')).toBeNull();
    expect(screen.queryByTestId('next-action-waiting')).toBeNull();
    expect(screen.queryByTestId('next-action-done')).toBeNull();
    await userEvent.click(screen.getByTestId('next-action-btn'));
    expect(props.onAct).toHaveBeenCalledWith(validateStage);
  });

  it('shows the default scope hint for a non-gate action', () => {
    renderPanel();
    expect(screen.getByTestId('scope-hint').textContent).toBe(
      'one button per directory — select another folder to work on its track'
    );
  });

  it('shows the approval hint for a gate action', () => {
    renderPanel({ state: GATE_STATE });
    expect(screen.getByTestId('scope-hint').textContent).toBe(
      'approval required — nothing runs without you'
    );
    expect(screen.getByTestId('next-action-btn').getAttribute('data-gate')).toBe('true');
  });

  it('renders the tagged console below the actions row', () => {
    renderPanel();
    const console_ = screen.getByTestId('track-console');
    expect(screen.getAllByTestId('console-line')).toHaveLength(LINES.length);
    expect(console_.parentElement).toBe(screen.getByTestId('scoped-pipeline-panel'));
  });
});

describe('ScopedPipelinePanel — trackNull quiet state', () => {
  it('shows a quiet line and ZERO buttons', () => {
    renderPanel({
      trackNull: true,
      dirLabel: 'other/',
      state: { kind: 'done' },
    });
    expect(screen.getByTestId('scoped-pipeline-panel')).toBeInTheDocument();
    expect(screen.getByTestId('pipe-scope').textContent).toContain('other/');
    expect(screen.getByText('no pipeline track for this directory')).toBeInTheDocument();
    expect(document.querySelectorAll('button')).toHaveLength(0);
    expect(screen.queryByTestId('next-action-btn')).toBeNull();
    expect(screen.queryByTestId('scope-hint')).toBeNull();
    expect(screen.queryByTestId('pipe-progress')).toBeNull();
  });
});
