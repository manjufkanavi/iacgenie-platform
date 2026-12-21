// SPDX-License-Identifier: MPL-2.0
/**
 * T4 (t_08b102d0) — IdeTopBar CLOUD/CONFIG segments are write-through selectors.
 *
 * Pins: CLOUD click flips optimistically then calls the store's write-through
 * action (which PUTs cloud_provider); a failed write REVERTS the flip and toasts;
 * CONFIG click during a live session shows a confirm dialog BEFORE any write;
 * compact mode renders without selectors. The legacy callback path (no projectId)
 * is covered by IdeWorkspaceShell.test.tsx and stays untouched.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import IdeTopBar from '../ui/IdeTopBar';
import { useAppStore } from '../store/useAppStore';
import toast from 'react-hot-toast';

const PROJECT_ID = 'proj-topbar-1';

const projects = vi.hoisted(() => ({ updateProject: vi.fn() }));
vi.mock('../services/projectService', () => ({
  __esModule: true,
  projectService: { updateProject: (...args: unknown[]) => projects.updateProject(...args) },
}));
vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

function seedStores(setProjectCloudProvider: ReturnType<typeof vi.fn>) {
  useAppStore.setState({
    currentProject: { id: PROJECT_ID, name: 'Atlas', cloud_provider: 'aws', cm_tool: 'none' } as never,
    setProject: vi.fn(),
    setProjectCloudProvider,
  } as never);
}

describe('IdeTopBar — write-through selectors (T4)', () => {
  let setProjectCloudProvider: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    vi.clearAllMocks();
    setProjectCloudProvider = vi.fn().mockResolvedValue(undefined);
    seedStores(setProjectCloudProvider);
    projects.updateProject.mockResolvedValue({ id: PROJECT_ID, cm_tool: 'ansible' });
  });

  it('CLOUD click flips optimistically and writes through the store action', async () => {
    // Hold the write pending so the optimistic flip is observable while it is
    // in flight (in the live app the parent then re-renders from the store
    // state the action seeds on success).
    let resolveWrite: (() => void) | undefined;
    setProjectCloudProvider.mockReturnValue(
      new Promise<void>((resolve) => {
        resolveWrite = resolve;
      }),
    );
    render(<IdeTopBar projectName="p" provider="AWS" cmTool="none" projectId={PROJECT_ID} />);
    await userEvent.click(screen.getByTestId('ide-cloud-gcp'));
    // The optimistic flip lands while the write is still in flight...
    await waitFor(() =>
      expect(screen.getByTestId('ide-cloud-gcp')).toHaveAttribute('aria-pressed', 'true'),
    );
    // ...and the persisted election went through PUT /api/projects.
    expect(setProjectCloudProvider).toHaveBeenCalledWith(PROJECT_ID, 'gcp');
    resolveWrite?.();
    await waitFor(() =>
      expect(screen.getByTestId('ide-cloud-gcp')).toHaveAttribute('aria-pressed', 'true'),
    );
  });

  it('failed CLOUD write reverts the flip and toasts', async () => {
    setProjectCloudProvider.mockRejectedValue(new Error('Unsupported cloud_provider'));
    render(<IdeTopBar projectName="p" provider="AWS" cmTool="none" projectId={PROJECT_ID} />);
    await userEvent.click(screen.getByTestId('ide-cloud-gcp'));
    // ...then the revert once the write fails.
    await waitFor(() =>
      expect(screen.getByTestId('ide-cloud-aws')).toHaveAttribute('aria-pressed', 'true'),
    );
    expect(screen.getByTestId('ide-cloud-gcp')).toHaveAttribute('aria-pressed', 'false');
    expect(toast.error).toHaveBeenCalled();
  });

  it('CONFIG click with a live session confirms before writing', async () => {
    render(
      <IdeTopBar
        projectName="p"
        provider="AWS"
        cmTool="none"
        projectId={PROJECT_ID}
        hasLiveSession
      />,
    );
    await userEvent.click(screen.getByTestId('ide-cm-ansible'));
    // No write happened yet — the confirm gate appeared instead.
    expect(projects.updateProject).not.toHaveBeenCalled();
    expect(screen.getByTestId('ide-cm-live-confirm')).toBeInTheDocument();

    await userEvent.click(screen.getByTestId('ide-cm-confirm'));
    await waitFor(() => expect(projects.updateProject).toHaveBeenCalledTimes(1));
    const [id, patch] = projects.updateProject.mock.calls[0];
    expect(id).toBe(PROJECT_ID);
    expect(patch).toMatchObject({ cm_tool: 'ansible' });
  });

  it('CONFIG click cancelling the live-session confirm writes nothing', async () => {
    render(
      <IdeTopBar
        projectName="p"
        provider="AWS"
        cmTool="none"
        projectId={PROJECT_ID}
        hasLiveSession
      />,
    );
    await userEvent.click(screen.getByTestId('ide-cm-puppet'));
    await userEvent.click(screen.getByTestId('ide-cm-cancel'));
    expect(projects.updateProject).not.toHaveBeenCalled();
    expect(screen.getByTestId('ide-cm-none')).toHaveAttribute('aria-pressed', 'true');
  });

  it('compact mode renders without selectors', () => {
    render(<IdeTopBar projectName="p" provider="AWS" cmTool="ansible" projectId={PROJECT_ID} compact />);
    expect(screen.queryByTestId('ide-cloud-seg')).toBeNull();
    expect(screen.queryByTestId('ide-cm-seg')).toBeNull();
    expect(screen.getByTestId('ide-topbar')).toBeInTheDocument();
  });
});
