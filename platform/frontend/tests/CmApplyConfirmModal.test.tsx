// SPDX-License-Identifier: MPL-2.0
/**
 * T6 — CmApplyConfirmModal contract: ansible dry-run-first + host-naming
 * second step; chef/puppet single confirm; cancel/Esc/backdrop semantics.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import CmApplyConfirmModal from '../ui/CmApplyConfirmModal';

describe('CmApplyConfirmModal', () => {
  it('renders nothing when closed', () => {
    render(
      <CmApplyConfirmModal open={false} tool="ansible" stageId="deploy" onConfirmed={vi.fn()} onCancel={vi.fn()} />
    );
    expect(screen.queryByTestId('cm-apply-confirm-modal')).toBeNull();
  });

  it('ansible primary action fires the safe dry run', () => {
    const onConfirmed = vi.fn();
    const onCancel = vi.fn();
    render(
      <CmApplyConfirmModal
        open
        tool="ansible"
        stageId="deploy"
        onConfirmed={onConfirmed}
        onCancel={onCancel}
      />
    );
    fireEvent.click(screen.getByTestId('cm-apply-dry-run'));
    expect(onConfirmed).toHaveBeenCalledWith({ dryRun: true });
    expect(onCancel).not.toHaveBeenCalled();
  });

  it('ansible real run names known hosts on the second step before confirming', () => {
    const onConfirmed = vi.fn();
    render(
      <CmApplyConfirmModal
        open
        tool="ansible"
        stageId="deploy"
        hosts={['web1', 'db1']}
        onConfirmed={onConfirmed}
        onCancel={vi.fn()}
      />
    );
    // Step 1 → "Real run" only ARMS the second step; nothing fires yet.
    fireEvent.click(screen.getByTestId('cm-apply-real-run'));
    expect(onConfirmed).not.toHaveBeenCalled();
    expect(screen.getByText(/Run against: web1, db1/)).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('cm-apply-confirm'));
    expect(onConfirmed).toHaveBeenCalledWith({ dryRun: false });
  });

  it('ansible real run without hosts falls back to the sandbox inventory wording', () => {
    const onConfirmed = vi.fn();
    render(
      <CmApplyConfirmModal
        open
        tool="ansible"
        stageId="deploy"
        onConfirmed={onConfirmed}
        onCancel={vi.fn()}
      />
    );
    fireEvent.click(screen.getByTestId('cm-apply-real-run'));
    expect(screen.getByText(/against the sandbox inventory/)).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('cm-apply-confirm'));
    expect(onConfirmed).toHaveBeenCalledWith({ dryRun: false });
  });

  it('chef confirms once, naming the cookbook-graph target', () => {
    const onConfirmed = vi.fn();
    render(
      <CmApplyConfirmModal open tool="chef" stageId="converge" onConfirmed={onConfirmed} onCancel={vi.fn()} />
    );
    expect(screen.getByText(/Converge the sandbox cookbook graph/)).toBeInTheDocument();
    // No two-step flow for chef: the dry-run/real-run pair never appears.
    expect(screen.queryByTestId('cm-apply-dry-run')).toBeNull();
    expect(screen.queryByTestId('cm-apply-real-run')).toBeNull();
    fireEvent.click(screen.getByTestId('cm-apply-confirm'));
    expect(onConfirmed).toHaveBeenCalledTimes(1);
    expect(onConfirmed.mock.calls[0][0]).toEqual({ dryRun: false });
  });

  it('puppet confirms once, naming the catalog-apply target', () => {
    const onConfirmed = vi.fn();
    render(
      <CmApplyConfirmModal open tool="puppet" stageId="apply" onConfirmed={onConfirmed} onCancel={vi.fn()} />
    );
    expect(screen.getByText(/Apply catalog against the sandbox/)).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('cm-apply-confirm'));
    expect(onConfirmed).toHaveBeenCalledTimes(1);
    expect(onConfirmed.mock.calls[0][0]).toEqual({ dryRun: false });
  });

  const setup = () => {
    const onConfirmed = vi.fn();
    const onCancel = vi.fn();
    const utils = render(
      <CmApplyConfirmModal open tool="ansible" stageId="deploy" onConfirmed={onConfirmed} onCancel={onCancel} />
    );
    return { ...utils, onConfirmed, onCancel };
  };

  it('Cancel button fires onCancel ONLY', () => {
    const { onConfirmed, onCancel } = setup();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirmed).not.toHaveBeenCalled();
  });

  it('Escape fires onCancel ONLY', () => {
    const { onConfirmed, onCancel } = setup();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirmed).not.toHaveBeenCalled();
  });

  it('backdrop mousedown fires onCancel; inner clicks do NOT', () => {
    const { onConfirmed, onCancel } = setup();
    const dialog = screen.getByTestId('cm-apply-confirm-modal');
    fireEvent.mouseDown(dialog); // target === currentTarget → backdrop hit
    expect(onCancel).toHaveBeenCalledTimes(1);

    fireEvent.mouseDown(screen.getByTestId('cm-apply-dry-run')); // inner button
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirmed).not.toHaveBeenCalled();
  });

  it('shows the SIM watermark badge in the header (honesty contract)', () => {
    render(
      <CmApplyConfirmModal open tool="chef" stageId="converge" onConfirmed={vi.fn()} onCancel={vi.fn()} />
    );
    const modal = screen.getByTestId('cm-apply-confirm-modal');
    expect(modal.getAttribute('role')).toBe('dialog');
    expect(modal.getAttribute('aria-modal')).toBe('true');
    // The shared watermark badge renders its compact token somewhere in the header.
    expect(modal.textContent).toContain('SIMULATED');
  });
});
