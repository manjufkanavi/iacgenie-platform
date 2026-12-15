// SPDX-License-Identifier: MPL-2.0
/**
 * ST-5 — Git Repositories tab honesty: sync health is never fabricated,
 * unconnected repos say "Not Monitored", and zero-run stats admit they have
 * no data instead of claiming 100% success.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import RepoSyncStatusBadge from '../settings/RepoSyncStatusBadge';
import SyncProgressPanel, { type SyncHealthData, type ExecutionRun } from '../settings/SyncProgressPanel';
import RepoConfigPanel from '../settings/RepoConfigPanel';
import { useAppStore } from '../store/useAppStore';

const svc = vi.hoisted(() => ({
  listGitRepositories: vi.fn(),
  listRuns: vi.fn(),
}));

vi.mock('../services/gitRepositoryService', () => ({
  __esModule: true,
  gitRepositoryService: {
    listGitRepositories: (...args: unknown[]) => svc.listGitRepositories(...args),
  },
}));

vi.mock('../services/gitOpsService', () => ({
  __esModule: true,
  gitOpsService: {
    listRuns: (...args: unknown[]) => svc.listRuns(...args),
  },
}));

vi.mock('react-hot-toast', () => {
  const toastFn = Object.assign((message: any) => message, { success: vi.fn(), error: vi.fn() });
  return { __esModule: true, default: toastFn, toast: toastFn };
});

const REPO = {
  id: 'repo-1',
  projectId: 'proj-1',
  name: 'widgets',
  provider: 'github',
  repo_url: 'https://github.com/acme/widgets',
  branch: 'main',
  access_token: 'tok',
};

const NOT_CONNECTED: SyncHealthData = {
  state: 'not-connected',
  lastSyncedAt: null,
  expectedSyncAt: null,
  currentBranch: 'main',
  targetBranch: 'main',
};

const mkRun = (over: Partial<ExecutionRun> = {}): ExecutionRun => ({
  id: 'run-1',
  type: 'plan',
  provider: 'github',
  status: 'success',
  commitHash: 'abc123def456789',
  duration: 42,
  startedAt: new Date('2026-12-01T10:00:00Z'),
  finishedAt: new Date('2026-12-01T10:00:42Z'),
  ...over,
});

function seedStore() {
  useAppStore.setState({
    currentProject: { id: 'proj-1', name: 'Atlas' } as never,
    navigate: vi.fn(),
  } as never);
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('RepoSyncStatusBadge — not-connected', () => {
  it('renders a neutral "Not Monitored" badge, never a fabricated "Synced"', () => {
    render(<RepoSyncStatusBadge syncState="not-connected" />);
    expect(screen.getByRole('status')).toHaveTextContent('Not Monitored');
    expect(screen.queryByText('Synced')).not.toBeInTheDocument();
  });

  it('explains in the tooltip that drift detection is not connected', async () => {
    const user = userEvent.setup();
    render(<RepoSyncStatusBadge syncState="not-connected" />);
    await user.hover(screen.getByRole('status'));
    const tooltip = await screen.findByRole('tooltip');
    expect(tooltip).toHaveTextContent('Drift detection is not connected — sync status unknown.');
    expect(tooltip).not.toHaveTextContent('Last Synced');
    expect(tooltip).not.toHaveTextContent('Target branch');
  });
});

describe('SyncProgressPanel — honest health and zero-run stats', () => {
  it('shows "Not Monitored" and "—" stats when there are no runs', () => {
    render(<SyncProgressPanel health={NOT_CONNECTED} runs={[]} />);
    expect(screen.getByText('Not Monitored')).toBeInTheDocument();
    expect(screen.getByText('Drift detection is not connected — sync status unknown.')).toBeInTheDocument();
    expect(screen.queryByText('100%')).not.toBeInTheDocument();
    expect(screen.getAllByText('—')).toHaveLength(2); // success rate + avg duration
    expect(screen.queryByText('0s')).not.toBeInTheDocument();
  });

  it('still computes real percentages when runs exist', () => {
    render(
      <SyncProgressPanel
        health={{ ...NOT_CONNECTED, state: 'completed', lastSyncedAt: new Date('2026-12-01T10:05:00Z') }}
        runs={[mkRun(), mkRun({ id: 'run-2', status: 'failed', commitHash: 'ffee001122334455' })]}
      />,
    );
    expect(screen.getByText('50%')).toBeInTheDocument();
    expect(screen.getByText('abc123d')).toBeInTheDocument(); // real sha chip
    expect(screen.queryByText('abc123def456')).not.toBeInTheDocument(); // old fake sha-as-message
  });
});

describe('RepoConfigPanel — no fabricated sync health', () => {
  it('marks every configured repo "Not Monitored" and keeps the real runs path', async () => {
    svc.listGitRepositories.mockResolvedValue([REPO]);
    svc.listRuns.mockResolvedValue({ runs: [], total: 0 });
    seedStore();
    render(<RepoConfigPanel />);

    expect(await screen.findByRole('status')).toHaveTextContent('Not Monitored');
    expect(screen.queryByText('Synced')).not.toBeInTheDocument();
    expect(screen.queryByText(/0m ago/)).not.toBeInTheDocument();
    await waitFor(() => expect(svc.listRuns).toHaveBeenCalledWith('repo-1', { limit: 50 }));
  });

  it('Sync Logs expansion shows the honest panel, not fabricated health', async () => {
    const user = userEvent.setup();
    svc.listGitRepositories.mockResolvedValue([REPO]);
    svc.listRuns.mockResolvedValue({ runs: [], total: 0 });
    seedStore();
    render(<RepoConfigPanel />);

    await user.click(await screen.findByRole('button', { name: 'Sync Logs' }));
    expect(await screen.findByText('Drift detection is not connected — sync status unknown.')).toBeInTheDocument();
    expect(screen.queryByText('100%')).not.toBeInTheDocument();
    expect(screen.getAllByText('—')).toHaveLength(2);
  });

  it('empty state points at the real creation flow', async () => {
    svc.listGitRepositories.mockResolvedValue([]);
    seedStore();
    render(<RepoConfigPanel />);

    const heading = await screen.findByText('No Configured Repositories');
    expect(heading.parentElement).toHaveTextContent('Add Git Repository');
    expect(screen.queryByText(/form on the left/i)).not.toBeInTheDocument();
  });
});
