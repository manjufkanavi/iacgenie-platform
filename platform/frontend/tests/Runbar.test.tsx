// SPDX-License-Identifier: MPL-2.0
/**
 * T3 — Runbar component contract.
 *
 * Proves (and only this file):
 *   (a) the 36px bar renders with data-testid="runbar";
 *   (b) always-visible stage chips mirror the resolved pipeline stages
 *       (infra track + elected CM track from resolvePipeline);
 *   (c) run-menu items call onRunStage with the right id and are disabled
 *       when prerequisites are unmet;
 *   (d) "⚡ Approve & apply" appears ONLY when pendingApprovalStageId is set
 *       and fires onRequestDeploy;
 *   (e) the scan pill reflects every status ('idle'|'running'|'pass'|'fail'|'off').
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import Runbar from '../ui/ide/Runbar';
import type { RunbarProps, RunbarScanStatus } from '../ui/ide/Runbar';

const baseProps = (overrides: Partial<RunbarProps> = {}): RunbarProps => ({
  cmTool: null,
  stageStates: {},
  scanStatus: 'idle',
  onRunStage: vi.fn(),
  onRequestDeploy: vi.fn(),
  ...overrides,
});

describe('Runbar — T3 runbar component', () => {
  it('(a) renders the runbar root', () => {
    render(<Runbar {...baseProps()} />);
    expect(screen.getByTestId('runbar')).toBeInTheDocument();
  });

  it('(b) renders a chip per resolved pipeline stage (infra track by default)', () => {
    render(<Runbar {...baseProps()} />);
    // opentofu track: format/init/validate/security/plan/apply
    for (const id of ['format', 'init', 'validate', 'security', 'plan', 'apply']) {
      expect(screen.getByTestId(`stage-chip-${id}`)).toBeInTheDocument();
    }
    // No CM track elected -> no ansible stages.
    expect(screen.queryByTestId('stage-chip-syntax-check')).not.toBeInTheDocument();
  });

  it('(b) adds the elected CM track chips and marks done/running states', () => {
    render(
      <Runbar
        {...baseProps({
          cmTool: 'ansible',
          stageStates: {
            format: { status: 'success' },
            init: { status: 'running', running: true },
          },
        })}
      />
    );
    expect(screen.getByTestId('stage-chip-syntax-check')).toBeInTheDocument();
    expect(screen.getByTestId('stage-chip-deploy')).toBeInTheDocument();
    expect(screen.getByTestId('stage-chip-format')).toHaveAttribute('data-state', 'done');
    expect(screen.getByTestId('stage-chip-init')).toHaveAttribute('data-state', 'running');
    expect(screen.getByTestId('stage-chip-validate')).toHaveAttribute('data-state', 'pending');
  });

  it('(c) clicking a run-menu item calls onRunStage with the right id', () => {
    const onRunStage = vi.fn();
    render(<Runbar {...baseProps({ onRunStage })} />);

    fireEvent.click(screen.getByTestId('run-menu-toggle'));
    expect(screen.getByTestId('run-menu')).toBeInTheDocument();

    // 'format' has no prerequisites -> enabled immediately.
    fireEvent.click(screen.getByTestId('run-menu-item-format'));
    expect(onRunStage).toHaveBeenCalledWith('format');
    // Selecting an item closes the menu.
    expect(screen.queryByTestId('run-menu')).not.toBeInTheDocument();
  });

  it('(c) run-menu items are disabled while prerequisites are unmet', () => {
    const view = render(<Runbar {...baseProps()} />);
    fireEvent.click(screen.getByTestId('run-menu-toggle'));

    // init requires format success -> disabled with an empty stage state.
    expect(screen.getByTestId('run-menu-item-init')).toBeDisabled();
    view.unmount();

    // Once format succeeded, init becomes enabled.
    const view2 = render(
      <Runbar {...baseProps({ stageStates: { format: { status: 'success' } } })} />
    );
    fireEvent.click(screen.getByTestId('run-menu-toggle'));
    expect(screen.getByTestId('run-menu-item-init')).toBeEnabled();
    view2.unmount();
  });

  it('(c) the apply menu item carries the ⌘↵ hint', () => {
    render(<Runbar {...baseProps({ stageStates: { format: { status: 'success' }, init: { status: 'success' }, validate: { status: 'success' }, security: { status: 'success' }, plan: { status: 'success' } } })} />);
    fireEvent.click(screen.getByTestId('run-menu-toggle'));
    const applyItem = screen.getByTestId('run-menu-item-apply');
    expect(applyItem).toHaveTextContent('⌘↵');
    expect(applyItem).toBeEnabled();
  });

  it('(d) approve button appears only when pendingApprovalStageId is set', () => {
    const { rerender } = render(<Runbar {...baseProps()} />);
    expect(screen.queryByTestId('approve-apply-btn')).not.toBeInTheDocument();

    const onRequestDeploy = vi.fn();
    rerender(
      <Runbar {...baseProps({ pendingApprovalStageId: 'apply', onRequestDeploy })} />
    );
    const btn = screen.getByTestId('approve-apply-btn');
    expect(btn).toBeInTheDocument();
    expect(btn).toHaveTextContent('⚡ Approve & apply');

    fireEvent.click(btn);
    expect(onRequestDeploy).toHaveBeenCalledTimes(1);
  });

  it('(e) the scan pill reflects every status', () => {
    const statuses: RunbarScanStatus[] = ['idle', 'running', 'pass', 'fail', 'off'];
    for (const status of statuses) {
      const { unmount } = render(<Runbar {...baseProps({ scanStatus: status })} />);
      const pill = screen.getByTestId('scan-pill');
      expect(pill).toHaveAttribute('data-status', status);
      expect(pill.textContent?.toLowerCase()).toContain(status);
      unmount();
    }
  });

  it('(e) scan pill click forwards to onOpenScan when provided', () => {
    const onOpenScan = vi.fn();
    render(<Runbar {...baseProps({ scanStatus: 'pass', onOpenScan })} />);
    fireEvent.click(screen.getByTestId('scan-pill'));
    expect(onOpenScan).toHaveBeenCalledTimes(1);
  });
});
