// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R2 — tearing a deployment down confirms in-page.
 *
 * window.confirm is gone from this page: the Delete row action opens the house
 * ConfirmDialog, the service is only called after an explicit confirm, and
 * Escape/Cancel leave the infrastructure in place.
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

import DeploymentsPage from '../pages/DeploymentsPage';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { deploymentService } from '../services/deploymentService';
import { generationService } from '../services/generationService';
import { toast } from 'react-hot-toast';

vi.mock('react-hot-toast', () => {
  const toastFn = Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() });
  // Both import styles exist in the codebase (`import toast` and `import { toast }`).
  return { default: toastFn, toast: toastFn };
});

vi.mock('../services/deploymentService', () => ({
  deploymentService: { listDeployments: vi.fn(), deleteDeployment: vi.fn() },
}));
vi.mock('../services/generationService', () => ({
  generationService: { listGenerations: vi.fn() },
}));

// The abilities endpoint is server truth; here we pin the "may teardown" branch.
vi.mock('../hooks/useAbilities', () => ({
  __esModule: true,
  useAbilities: () => ({
    can: () => true,
    isDestructive: () => false,
    role: 'admin',
    source: 'server',
    overrides: [],
    loading: false,
    error: null,
    refresh: async () => {},
  }),
}));

const PROJECT = { id: 'proj-1', name: 'Payments Platform', description: '' };

const DEPLOYMENT = {
  id: 'dep-1',
  userId: 'u-1',
  projectId: 'proj-1',
  generationId: 'gen-1',
  provider: 'aws',
  region: 'us-east-1',
  credentialsId: '',
  status: 'SUCCESS',
  logs: [],
  outputs: {},
  createdAt: '2026-12-01T10:00:00Z',
  updatedAt: '2026-12-01T10:00:00Z',
};

const renderPage = () =>
  render(
    <MemoryRouter initialEntries={['/deployments']}>
      <DeploymentsPage />
    </MemoryRouter>,
  );

const openTeardownDialog = async () => {
  renderPage();
  await waitFor(() => expect(screen.getByText('dep-1')).toBeInTheDocument());
  await userEvent.click(screen.getByRole('button', { name: /^delete$/i }));
  return screen.findByRole('dialog');
};

beforeEach(() => {
  vi.clearAllMocks();
  useAppStore.setState({ currentProject: PROJECT, user: null });
  useProjectStore.setState({ currentProjectId: PROJECT.id });
  (deploymentService.listDeployments as any).mockResolvedValue([DEPLOYMENT]);
  (generationService.listGenerations as any).mockResolvedValue({ generations: [] });
});

describe('teardown confirmation (UX-R2)', () => {
  it('opens a real dialog — window.confirm is never consulted', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm');
    const dialog = await openTeardownDialog();
    expect(within(dialog).getByRole('heading', { level: 2, name: /delete deployment/i })).toBeInTheDocument();
    expect(confirmSpy).not.toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  it('calls the service only after the dialog is confirmed, then drops the row', async () => {
    (deploymentService.deleteDeployment as any).mockResolvedValue(undefined);
    const dialog = await openTeardownDialog();
    expect(deploymentService.deleteDeployment).not.toHaveBeenCalled();

    await userEvent.click(within(dialog).getByRole('button', { name: /^delete$/i }));

    await waitFor(() =>
      expect(deploymentService.deleteDeployment).toHaveBeenCalledWith('proj-1', 'dep-1'),
    );
    await waitFor(() => expect(screen.queryByText('dep-1')).toBeNull());
    expect(toast.success).toHaveBeenCalledWith('Deployment deleted successfully');
  });

  it('Escape cancels the teardown and leaves the deployment in place', async () => {
    await openTeardownDialog();
    await userEvent.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(deploymentService.deleteDeployment).not.toHaveBeenCalled();
    expect(screen.getByText('dep-1')).toBeInTheDocument();
  });

  it('Cancel closes the dialog without deleting', async () => {
    const dialog = await openTeardownDialog();
    await userEvent.click(within(dialog).getByRole('button', { name: /^cancel$/i }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(deploymentService.deleteDeployment).not.toHaveBeenCalled();
  });
});
