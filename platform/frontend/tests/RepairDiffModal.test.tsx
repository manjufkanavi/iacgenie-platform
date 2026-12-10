// SPDX-License-Identifier: MPL-2.0

import { describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';

// Monaco never boots in unit tests: the diff preview's monaco calls are stubbed.
vi.mock('monaco-editor', () => ({
  editor: {
    defineTheme: () => undefined,
    setModelMarkers: () => undefined,
    setTheme: () => undefined,
    createDiffEditor: () => ({
      dispose: () => undefined,
      setModel: () => undefined,
    }),
    createModel: () => ({
      getValue: () => '',
      setValue: () => undefined,
      dispose: () => undefined,
    }),
  },
}));

import RepairDiffModal from '../pipeline/RepairDiffModal';
import type { RepairDiffModalProps } from '../pipeline/RepairDiffModal';
import type { RepairFileDiff } from '../pipeline/repairDiffUtils';

const META = {
  snapshotName: 'pre-repair-20240101',
  stage: 'validate',
  attempt: 2,
  createdAt: '2024-01-01T10:00:00Z',
};

const DIFFS: RepairFileDiff[] = [
  { path: 'main.tf', before: 'resource "a" {}\n', after: 'resource "a" { count = 1 }\n', added: 1, removed: 1 },
  { path: 'fix.tf', before: '', after: 'resource "b" {}\n', added: 1, removed: 0 },
];

const HISTORY = [
  {
    id: 'run-1',
    stage: 'validate',
    attempt: 1,
    status: 'failed',
    exit_code: 1,
    duration_ms: 42,
    created_at: '2024-01-01T09:59:00Z',
  },
  {
    id: 'run-2',
    stage: 'validate',
    attempt: 2,
    status: 'success',
    exit_code: 0,
    duration_ms: 31,
    created_at: '2024-01-01T10:00:00Z',
  },
];

const renderModal = (overrides: Partial<RepairDiffModalProps> = {}) => {
  const props: RepairDiffModalProps = {
    open: true,
    sessionId: 'sess-1',
    themeMode: 'dark',
    meta: META,
    diffs: DIFFS,
    history: HISTORY,
    busy: null,
    onClose: vi.fn(),
    onAccept: vi.fn(),
    onRevert: vi.fn(),
    onRetry: vi.fn(),
    onRefresh: vi.fn(),
    ...overrides,
  };
  render(<RepairDiffModal {...props} />);
  return props;
};

describe('RepairDiffModal', () => {
  it('renders nothing while closed', () => {
    renderModal({ open: false });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('shows the loading state until the probe answers', () => {
    renderModal({ meta: null, diffs: null });
    expect(screen.getByText('Loading repair history…')).toBeInTheDocument();
    expect(screen.queryByTestId('monaco-diff-preview')).not.toBeInTheDocument();
  });

  it('says so plainly when the probe found no differences', () => {
    renderModal({ diffs: [] });
    expect(screen.getByText('No content differences against the retained snapshots.')).toBeInTheDocument();
    expect(screen.queryByTestId('monaco-diff-preview')).not.toBeInTheDocument();
  });

  it('feeds the reused DiffPanel with the mapped resources', () => {
    renderModal();
    // DiffPanel's summary counts, derived purely from the mapped diffs.
    const panel = screen.getByRole('table', { name: 'Infrastructure plan diff' });
    expect(panel.textContent).toContain('1 to create');
    expect(panel.textContent).toContain('1 to update');
    expect(panel.textContent).toContain('0 to destroy');
    expect(screen.getByTestId('monaco-diff-preview')).toBeInTheDocument();
  });

  it('lists every changed file and switches selection without breaking', () => {
    renderModal();
    const mainButton = screen.getByRole('button', { name: 'Show diff for main.tf' });
    const fixButton = screen.getByRole('button', { name: 'Show diff for fix.tf' });
    expect(mainButton).toBeInTheDocument();
    expect(fixButton).toBeInTheDocument();
    // Added/removed counters ride along with each path.
    expect(mainButton.textContent).toContain('+1');
    expect(mainButton.textContent).toContain('\u22121');
    expect(fixButton.textContent).toContain('+1');

    fireEvent.click(fixButton);
    // Selecting another file keeps the diff view alive (no crash, no empty state).
    expect(screen.queryByText('No content differences against the retained snapshots.')).not.toBeInTheDocument();

    fireEvent.click(mainButton);
    expect(screen.getByTestId('monaco-diff-preview')).toBeInTheDocument();
  });

  it('fires the four footer callbacks', () => {
    const props = renderModal();

    fireEvent.click(screen.getByRole('button', { name: /Accept/ }));
    fireEvent.click(screen.getByRole('button', { name: /Revert/ }));
    fireEvent.click(screen.getByRole('button', { name: /Retry/ }));
    fireEvent.click(screen.getByRole('button', { name: /Refresh/ }));

    expect(props.onAccept).toHaveBeenCalledTimes(1);
    expect(props.onRevert).toHaveBeenCalledTimes(1);
    expect(props.onRetry).toHaveBeenCalledTimes(1);
    expect(props.onRefresh).toHaveBeenCalledTimes(1);
  });

  it('disables Revert/Retry with honest labels while busy', () => {
    const reverting = renderModal({ busy: 'revert' });
    const revertButton = screen.getByRole('button', { name: /Reverting…/ });
    expect(revertButton).toBeDisabled();
    expect(screen.getByRole('button', { name: /^Retry$/ })).not.toBeDisabled();
    fireEvent.click(revertButton);
    expect(reverting.onRevert).not.toHaveBeenCalled();
    cleanup();

    renderModal({ busy: 'retry' });
    const retryButton = screen.getByRole('button', { name: /Retrying…/ });
    expect(retryButton).toBeDisabled();
    expect(screen.getByRole('button', { name: /^Revert$/ })).not.toBeDisabled();
  });

  it('closes on Escape and on a backdrop click', () => {
    const props = renderModal();

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(props.onClose).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('dialog').parentElement as HTMLElement);
    expect(props.onClose).toHaveBeenCalledTimes(2);
  });

  it('renders the run ledger rows verbatim', () => {
    renderModal();
    expect(screen.getByText('Run history')).toBeInTheDocument();
    const rows = screen.getAllByText('validate');
    expect(rows.length).toBeGreaterThanOrEqual(HISTORY.length);
    expect(screen.getByText('42')).toBeInTheDocument();
    expect(screen.getByText('2024-01-01T09:59:00Z')).toBeInTheDocument();
  });

  it('states the header facts coming from the snapshot metadata', () => {
    renderModal();
    expect(screen.getByRole('heading', { name: 'AI repair — validate' })).toBeInTheDocument();
    expect(screen.getByText(/pre-repair-20240101/)).toBeInTheDocument();
    expect(screen.getByText(/attempt 2/)).toBeInTheDocument();
  });
});
