// SPDX-License-Identifier: MPL-2.0
/**
 * P3a — unit tests for ui/PipelineGraph.tsx (GitHub-Actions-style stage graph).
 *
 * Covers: node rendering (labels/cmds), locked gates, progress fill, status
 * icon mapping, header title states, the internal elapsed timer, click
 * semantics mirrored from the old rail, expandable step details, the CM-track
 * placeholder (P4), the action bar, the repair chip and the security badge.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import PipelineGraph from '../ui/PipelineGraph';
import type { PipelineGraphProps } from '../ui/PipelineGraph';
import type { TofuStage } from '../ui/TofuWorkflowStatusBar';

const IDS = ['format', 'init', 'validate', 'security', 'plan', 'apply'] as const;
const LABELS: Record<(typeof IDS)[number], string> = {
  format: 'Format',
  init: 'Init',
  validate: 'Validate',
  security: 'Security',
  plan: 'Plan',
  apply: 'Apply',
};
const CMDS: Record<(typeof IDS)[number], string> = {
  format: 'tofu fmt -recursive ./tofu',
  init: 'tofu init -backend=false',
  validate: 'tofu validate -json',
  security: 'trivy config + checkov -d .',
  plan: 'tofu plan -out=tfplan',
  apply: 'tofu apply tfplan · floci-native',
};

type StageOverride = Partial<Pick<TofuStage, 'status' | 'errorLog'>>;

const makeStages = (overrides: Partial<Record<(typeof IDS)[number], StageOverride>> = {}): TofuStage[] =>
  IDS.map((id) => ({ id, label: LABELS[id], status: 'idle', ...overrides[id] }));

const makeProps = (over: Partial<PipelineGraphProps> = {}): PipelineGraphProps => ({
  stages: makeStages(),
  isExecuting: false,
  onRunWorkflow: vi.fn(),
  onRunStage: vi.fn(),
  onFixWithAi: vi.fn(),
  ...over,
});

const nodeOf = (id: string): HTMLElement => screen.getByTestId(`pipeline-node-${id}`);

afterEach(() => {
  vi.useRealTimers();
});

describe('PipelineGraph', () => {
  it('renders 6 infra nodes with exact labels and cmd strings', () => {
    render(<PipelineGraph {...makeProps()} />);
    expect(screen.getByTestId('pipeline-graph')).toBeInTheDocument();
    for (const id of IDS) {
      expect(nodeOf(id)).toBeInTheDocument();
      expect(nodeOf(id)).toHaveAttribute('data-status', 'idle');
    }
    for (const id of IDS) {
      // The label is the direct text of the node-name element; its clickable
      // parent is what the panel tests locate it through.
      const nameEl = screen.getByText(LABELS[id]);
      expect(nameEl.className).toBe('pg-node-name');
      expect(nameEl.parentElement?.classList.contains('cursor-pointer')).toBe(true);
      expect(screen.getByText(CMDS[id])).toBeInTheDocument();
    }
    expect(screen.getByTestId('pipeline-sub')).toHaveTextContent('infra · 6 stages');
  });

  it('renders a locked node for a disabled gate with tooltip + title', () => {
    render(
      <PipelineGraph
        {...makeProps({
          eligibility: { init: { enabled: false, reason: 'Requires Init to succeed first' } },
        })}
      />
    );
    const node = nodeOf('init');
    expect(node).toHaveClass('pg-node--locked');
    const card = node.querySelector('.pg-node-card');
    expect(card?.classList.contains('cursor-not-allowed')).toBe(true);
    expect(screen.getByTestId('pipeline-lock')).toBeInTheDocument();
    expect(
      screen.getByText('Init is locked — Requires Init to succeed first')
    ).toBeInTheDocument();
    expect(card).toHaveAttribute('title', 'Init is locked — Requires Init to succeed first');
  });

  it('computes the progress fill: partial, complete and failed states', () => {
    const { rerender } = render(
      <PipelineGraph
        {...makeProps({ stages: makeStages({ format: { status: 'success' }, init: { status: 'success' } }) })}
      />
    );
    let fill = screen.getByTestId('pipeline-progress-fill');
    expect(fill).toHaveAttribute('data-progress', '2/6');
    expect(parseFloat(fill.style.width)).toBeCloseTo((2 / 6) * 100, 2);

    rerender(
      <PipelineGraph
        {...makeProps({
          stages: makeStages({
            format: { status: 'success' },
            init: { status: 'success' },
            validate: { status: 'success' },
            security: { status: 'success' },
            plan: { status: 'success' },
            apply: { status: 'success' },
          }),
        })}
      />
    );
    fill = screen.getByTestId('pipeline-progress-fill');
    expect(fill).toHaveAttribute('data-progress', '6/6');
    expect(fill).toHaveClass('is-done');

    rerender(
      <PipelineGraph {...makeProps({ stages: makeStages({ format: { status: 'failed' } }) })} />
    );
    expect(screen.getByTestId('pipeline-progress-fill')).toHaveClass('is-failed');
  });

  it('maps statuses to icons: idle glyph, spinning runner, emerald check, red X', () => {
    render(
      <PipelineGraph
        {...makeProps({
          stages: makeStages({
            init: { status: 'running' },
            validate: { status: 'success' },
            plan: { status: 'failed', errorLog: 'boom' },
          }),
        })}
      />
    );
    expect(nodeOf('format').querySelector('[data-status-icon="idle"]')).not.toBeNull();
    expect(nodeOf('init').querySelector('[data-status-icon="running"] .pg-spin')).not.toBeNull();
    expect(nodeOf('validate').querySelector('[data-status-icon="success"]')).not.toBeNull();
    expect(nodeOf('validate').querySelector('[class*="emerald"]')).not.toBeNull();
    expect(nodeOf('plan').querySelector('[data-status-icon="failed"]')).not.toBeNull();
    expect(nodeOf('plan').querySelector('[class*="bg-red-500"]')).not.toBeNull();
  });

  it('drives the header title state machine', () => {
    const { rerender } = render(<PipelineGraph {...makeProps()} />);
    expect(screen.getByText('Pipeline ready')).toBeInTheDocument();

    rerender(<PipelineGraph {...makeProps({ isExecuting: true })} />);
    expect(screen.getByText('Running pipeline…')).toBeInTheDocument();

    rerender(<PipelineGraph {...makeProps({ stages: makeStages({ init: { status: 'failed' } }) })} />);
    expect(screen.getByText('Pipeline stopped — error')).toBeInTheDocument();

    rerender(
      <PipelineGraph
        {...makeProps({
          stages: makeStages({
            format: { status: 'success' },
            init: { status: 'success' },
            validate: { status: 'success' },
            security: { status: 'success' },
            plan: { status: 'success' },
            apply: { status: 'success' },
          }),
        })}
      />
    );
    expect(screen.getByText('Pipeline complete ✓')).toBeInTheDocument();
  });

  it('ticks an internal timer while executing and freezes it after', () => {
    vi.useFakeTimers();
    const { rerender } = render(<PipelineGraph {...makeProps({ isExecuting: true })} />);
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(screen.getByTestId('pipeline-timer')).toHaveTextContent('1.0s');

    rerender(<PipelineGraph {...makeProps({ isExecuting: false })} />);
    act(() => {
      vi.advanceTimersByTime(5000);
    });
    expect(screen.getByTestId('pipeline-timer')).toHaveTextContent('1.0s');
    vi.useRealTimers();
  });

  it('mirrors the old-rail click semantics (run / locked / executing / failed)', () => {
    const onRunStage = vi.fn();
    const onFixWithAi = vi.fn();
    const onCancel = vi.fn();
    const { rerender } = render(
      <PipelineGraph
        {...makeProps({
          eligibility: { validate: { enabled: true }, init: { enabled: false, reason: 'waiting' } },
          onRunStage,
          onFixWithAi,
          onCancel,
          stages: makeStages({ validate: { status: 'failed', errorLog: 'syntax error at line 3' } }),
        })}
      />
    );

    // A failed node stays clickable (old-rail rule) — its click semantics are
    // asserted at the bottom of this test.
    expect(
      (nodeOf('validate').querySelector('.pg-node-card') as HTMLElement).classList.contains(
        'cursor-pointer'
      )
    ).toBe(true);

    // Locked node is a no-op.
    fireEvent.click(nodeOf('init').querySelector('.pg-node-card') as HTMLElement);
    expect(onRunStage).not.toHaveBeenCalled();

    // Executing blocks discrete runs even on eligible nodes.
    rerender(
      <PipelineGraph
        {...makeProps({
          isExecuting: true,
          eligibility: { validate: { enabled: true } },
          onRunStage,
          onFixWithAi,
          onCancel,
        })}
      />
    );
    fireEvent.click(screen.getByTestId('pipeline-cancel'));
    expect(onCancel).toHaveBeenCalledTimes(1);
    fireEvent.click(nodeOf('format').querySelector('.pg-node-card') as HTMLElement);
    expect(onRunStage).not.toHaveBeenCalled();

    // A failed node click toggles the inline detail instead of running.
    rerender(
      <PipelineGraph
        {...makeProps({
          eligibility: { validate: { enabled: true }, init: { enabled: false, reason: 'waiting' } },
          onRunStage,
          onFixWithAi,
          onCancel,
          stages: makeStages({ validate: { status: 'failed', errorLog: 'syntax error at line 3' } }),
        })}
      />
    );
    fireEvent.click(nodeOf('validate').querySelector('.pg-node-card') as HTMLElement);
    expect(onRunStage).not.toHaveBeenCalled();
    expect(nodeOf('validate')).toHaveClass('pg-node--open');
    expect(nodeOf('validate').querySelector('.pg-node-detail .det-error')).not.toBeNull();
    expect(
      screen.getByText(/Validate Failed — OpenTofu reported errors/)
    ).toBeInTheDocument();
    const strip = screen.getByTestId('pipeline-failure-strip');
    fireEvent.click(within(strip).getByRole('button', { name: /Fix with AI/i }));
    expect(onFixWithAi).toHaveBeenCalledWith('validate', 'syntax error at line 3');
  });

  it('runs an eligible idle stage when clicked', () => {
    const onRunStage = vi.fn();
    render(
      <PipelineGraph
        {...makeProps({ eligibility: { validate: { enabled: true } }, onRunStage })}
      />
    );
    fireEvent.click(nodeOf('validate').querySelector('.pg-node-card') as HTMLElement);
    expect(onRunStage).toHaveBeenCalledWith('validate');
  });

  it('the details toggle stops propagation and reveals cmd + one-liner', () => {
    const onRunStage = vi.fn();
    render(
      <PipelineGraph
        {...makeProps({ eligibility: { format: { enabled: true } }, onRunStage })}
      />
    );
    fireEvent.click(screen.getByTestId('pipeline-node-details-format'));
    expect(onRunStage).not.toHaveBeenCalled();
    expect(nodeOf('format')).toHaveClass('pg-node--open');
    const detail = nodeOf('format').querySelector('.pg-node-detail');
    expect(detail?.querySelector('.det-cmd code')?.textContent).toBe('tofu fmt -recursive ./tofu');
    expect(
      screen.getByText(
        'Deterministic formatter — no AI. Rewrites whitespace/alignment so the next stages diff cleanly.'
      )
    ).toBeInTheDocument();
  });

  it('omits the CM track by default and renders it only with cmStages', () => {
    const { rerender } = render(<PipelineGraph {...makeProps()} />);
    expect(screen.queryByTestId('pipeline-cm-track')).toBeNull();

    const onRunCmStage = vi.fn();
    rerender(
      <PipelineGraph
        {...makeProps({
          cmTrackTitle: 'CONFIGURE · ANSIBLE',
          onRunCmStage,
          cmStages: [
            { id: 'configure', label: 'Configure', cmd: 'ansible-playbook site.yml', status: 'idle' },
            { id: 'verify', label: 'Verify', cmd: 'ansible-lint .', status: 'idle' },
          ],
        })}
      />
    );
    const track = screen.getByTestId('pipeline-cm-track');
    expect(track).toBeInTheDocument();
    expect(screen.getByText('CONFIGURE · ANSIBLE')).toBeInTheDocument();
    expect(screen.getByText('configuration-management track')).toBeInTheDocument();
    expect(screen.getByTestId('pipeline-cm-node-configure')).toBeInTheDocument();
    expect(screen.getByTestId('pipeline-cm-node-verify')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('pipeline-cm-node-configure'));
    expect(onRunCmStage).toHaveBeenCalledWith('configure');
    expect(screen.getByTestId('pipeline-sub')).toHaveTextContent('infra (6) → configure');
  });

  it('action bar: cancel while executing, otherwise run/re-run with disabled support', () => {
    const onRunWorkflow = vi.fn();
    const onCancel = vi.fn();
    const { rerender } = render(
      <PipelineGraph {...makeProps({ isExecuting: true, onCancel })} />
    );
    fireEvent.click(screen.getByTestId('pipeline-cancel'));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('pipeline-run-all')).toBeNull();

    rerender(<PipelineGraph {...makeProps({ onRunWorkflow })} />);
    expect(screen.getByTestId('pipeline-run-all')).toHaveTextContent('Run Pipeline');

    rerender(
      <PipelineGraph {...makeProps({ onRunWorkflow, stages: makeStages({ plan: { status: 'failed' } }) })} />
    );
    expect(screen.getByTestId('pipeline-run-all')).toHaveTextContent('Re-run Checks');

    rerender(
      <PipelineGraph {...makeProps({ onRunWorkflow, runDisabled: true, runTooltip: 'nope' })} />
    );
    const run = screen.getByTestId('pipeline-run-all');
    expect(run).toBeDisabled();
    expect(run).toHaveAttribute('title', 'nope');
    fireEvent.click(run);
    expect(onRunWorkflow).not.toHaveBeenCalled();

    rerender(<PipelineGraph {...makeProps({ onRunWorkflow })} />);
    fireEvent.click(screen.getByTestId('pipeline-run-all'));
    expect(onRunWorkflow).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('pipeline-status-line')).toBeInTheDocument();
  });

  it('renders the repair chip only on the repairing stage', () => {
    render(
      <PipelineGraph {...makeProps({ repairChip: { stageId: 'plan', attempt: 2, maxAttempts: 3 } })} />
    );
    expect(nodeOf('plan')).toHaveTextContent('AI repairing · 2/3');
    expect(nodeOf('plan').querySelector('.pg-repair-chip')).not.toBeNull();
    expect(nodeOf('validate').querySelector('.pg-repair-chip')).toBeNull();
  });

  it('shows the findings-count badge on Security when the verdict fails', () => {
    render(
      <PipelineGraph
        {...makeProps({
          securityOutcome: { verdict: 'fail', findings: [{}, {}] },
          stages: makeStages({ security: { status: 'failed' } }),
        })}
      />
    );
    expect(screen.getByTestId('pipeline-security-badge')).toHaveTextContent('2');
  });
});
