// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R2 — tearing a deployment down confirms in-page.
 *
 * window.confirm is gone from this page: the Delete row action opens the house
 * ConfirmDialog, the service is only called after an explicit confirm, and
 * Escape/Cancel leave the infrastructure in place.
 */
import { describe, expect, it, afterEach, beforeEach, vi } from 'vitest';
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

/** A realistic UUID-ish pair: long enough to truncate, distinct head and tail. */
const UUID_DEPLOYMENT = {
  ...DEPLOYMENT,
  id: '3f9a1c2e-7b64-4d08-9c31-5e2a7d84b106',
  generationId: 'b1065e2a-7d84-4c31-9a1c-2e7b644d089c',
};

const TRUNCATED_UUID_ID = '3f9a1c2e…b106';

/**
 * jsdom 27 implements NEITHER `navigator.clipboard` NOR `document.execCommand`, so the
 * stub is the only way to reach the success path — and the absence of a stub is itself
 * the "clipboard missing" case the page has to survive.
 */
const stubClipboard = (impl: (text: string) => Promise<void> = async () => undefined) => {
  const writeText = vi.fn(impl);
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
  return writeText;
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

describe('deployments table UX (UX-R9)', () => {
  afterEach(() => {
    Reflect.deleteProperty(navigator, 'clipboard');
  });

  const loadOne = async (deployment = DEPLOYMENT) => {
    (deploymentService.listDeployments as any).mockResolvedValue([deployment]);
    renderPage();
    return screen.findByTestId(`deployment-row-${deployment.id}`);
  };

  it('shows shape-matched skeleton rows while loading, not a bare sentence', async () => {
    (deploymentService.listDeployments as any).mockReturnValue(new Promise(() => {})); // never resolves
    renderPage();

    const loading = await screen.findByTestId('deployments-loading-state');
    expect(loading).toHaveAttribute('role', 'status');
    expect(loading).toHaveAttribute('aria-live', 'polite');
    // The old visible sentence survives for assistive tech instead of the table.
    expect(within(loading).getByText(/loading deployments/i)).toBeInTheDocument();
    // 3 frames x 6 columns.
    expect(loading.querySelectorAll('.animate-shimmer').length).toBeGreaterThanOrEqual(9);
    expect(screen.queryByRole('table')).toBeNull();
  });

  it('echoes active filters as removable chips and clears them all at once', async () => {
    await loadOne();
    expect(screen.queryByTestId('deployments-filter-chips')).toBeNull();

    await userEvent.selectOptions(screen.getByLabelText('Filter by Status'), 'failed');
    await userEvent.selectOptions(screen.getByLabelText('Filter by Provider'), 'aws');

    const chips = screen.getByTestId('deployments-filter-chips');
    expect(chips).toHaveAttribute('aria-label', 'Active filters');
    expect(within(chips).getByText('Status: Failed')).toBeInTheDocument();
    expect(within(chips).getByText('Provider: AWS')).toBeInTheDocument();

    await userEvent.click(screen.getByTestId('deployments-filter-remove-status'));
    expect(screen.getByLabelText('Filter by Status')).toHaveValue('all');
    expect(within(chips).queryByText('Status: Failed')).toBeNull();
    expect(within(chips).getByText('Provider: AWS')).toBeInTheDocument();

    await userEvent.click(screen.getByTestId('deployments-clear-filters'));
    expect(screen.getByLabelText('Filter by Status')).toHaveValue('all');
    expect(screen.getByLabelText('Filter by Provider')).toHaveValue('all');
    expect(screen.queryByTestId('deployments-filter-chips')).toBeNull();
  });

  it('narrows the table through the chips without touching the service call', async () => {
    (deploymentService.listDeployments as any).mockResolvedValue([
      DEPLOYMENT,
      { ...DEPLOYMENT, id: 'dep-2', status: 'FAILED', provider: 'gcp', region: 'us-west-2' },
    ]);
    renderPage();
    await screen.findByTestId('deployment-row-dep-1');

    await userEvent.selectOptions(screen.getByLabelText('Filter by Status'), 'failed');

    expect(screen.queryByTestId('deployment-row-dep-1')).toBeNull();
    expect(screen.getByTestId('deployment-row-dep-2')).toBeInTheDocument();
    // Client-side narrowing: no refetch was fired by changing a filter.
    expect(deploymentService.listDeployments).toHaveBeenCalledTimes(1);
  });

  it('truncates hash-length ids and keeps the full value in the title', async () => {
    const row = await loadOne(UUID_DEPLOYMENT);

    const cell = screen.getByTestId(`deployment-id-${UUID_DEPLOYMENT.id}`);
    expect(cell).toHaveTextContent(TRUNCATED_UUID_ID);
    expect(cell).toHaveAttribute('title', UUID_DEPLOYMENT.id);
    expect(cell.className).toContain('font-mono');
    // The generation sub-line keeps its copy but can no longer widen the column.
    expect(within(row).getByText(/Generation: b1065e2a/)).toBeInTheDocument();
  });

  it('leaves short ids whole', async () => {
    await loadOne();
    expect(screen.getByTestId('deployment-id-dep-1')).toHaveTextContent('dep-1');
  });

  it('copies the FULL id and confirms with a check for ~1.5s', async () => {
    const writeText = stubClipboard();
    await loadOne(UUID_DEPLOYMENT);

    await userEvent.click(screen.getByTestId(`deployment-copy-${UUID_DEPLOYMENT.id}`));

    await waitFor(() => expect(writeText).toHaveBeenCalledWith(UUID_DEPLOYMENT.id));
    const button = screen.getByTestId(`deployment-copy-${UUID_DEPLOYMENT.id}`);
    expect(button).toHaveAttribute('aria-label', 'Deployment ID copied');
    expect(button.querySelector('svg.lucide-check')).toBeInTheDocument();

    await waitFor(
      () => expect(screen.getByTestId(`deployment-copy-${UUID_DEPLOYMENT.id}`).getAttribute('aria-label')).toMatch(/^Copy deployment ID/),
      { timeout: 3000 },
    );
  });

  it('degrades to an honest toast when the clipboard refuses', async () => {
    stubClipboard(async () => {
      throw new Error('denied');
    });
    await loadOne();

    await userEvent.click(screen.getByTestId('deployment-copy-dep-1'));

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith('Clipboard unavailable \u2014 copy the ID manually'),
    );
    expect(screen.getByTestId('deployment-row-dep-1')).toBeInTheDocument();
    expect(screen.getByTestId('deployment-copy-dep-1').getAttribute('aria-label')).toMatch(/^Copy deployment ID/);
  });

  it('survives a browser with no clipboard API at all', async () => {
    // jsdom's default: navigator.clipboard is undefined. No stub, no crash.
    await loadOne();
    await userEvent.click(screen.getByTestId('deployment-copy-dep-1'));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith('Clipboard unavailable \u2014 copy the ID manually'),
    );
  });

  it('gives rows a hover/click affordance that opens the logs slide-over', async () => {
    const row = await loadOne();
    expect(row.className).toContain('cursor-pointer');
    expect(row.className).toMatch(/hover:bg-/);
    expect(row.className).toMatch(/dark:hover:bg-/);

    await userEvent.click(row);
    expect(await screen.findByText('Deployment Logs')).toBeInTheDocument();
  });

  it('keeps row clicks out of the permission-gated row actions', async () => {
    await loadOne();

    await userEvent.click(screen.getByRole('button', { name: /^delete$/i }));

    // Teardown confirms in-page (UX-R2) and the logs slide-over must NOT also open.
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
    expect(screen.queryByText('Deployment Logs')).toBeNull();
    await userEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: /^cancel$/i }));
    expect(screen.getByTestId('deployment-row-dep-1')).toBeInTheDocument();
  });
});
