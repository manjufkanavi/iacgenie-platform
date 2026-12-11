// SPDX-License-Identifier: MPL-2.0
/**
 * U1.7 — the dashboard stops lying: a missing billing setup is an empty state
 * (not a permanent red chip), every stat tile is a doorway, and the recent
 * generations list leads with the OUTCOME.
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import DashboardPage from '../pages/DashboardPage';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { generationService } from '../services/generationService';
import { deploymentService } from '../services/deploymentService';
import { billingService } from '../services/billingService';
import { projectService } from '../services/projectService';
import { workflowService } from '../services/workflowService';
import { driftService } from '../services/driftService';
import toast from 'react-hot-toast';

vi.mock('react-hot-toast', () => ({
  default: Object.assign((message: any) => message, {
    error: vi.fn(),
    success: vi.fn(),
  }),
}));
vi.mock('../components/FirstRunWizard', () => ({ default: () => <div data-testid="stub-first-run-wizard" /> }));

vi.mock('../services/generationService', () => ({
  generationService: {
    listGenerations: vi.fn(),
    retryGeneration: vi.fn(),
  },
}));
vi.mock('../services/deploymentService', () => ({
  deploymentService: { listDeployments: vi.fn() },
}));
vi.mock('../services/billingService', () => ({
  billingService: { getBillingInfo: vi.fn() },
}));
vi.mock('../services/projectService', () => ({
  projectService: { listProjects: vi.fn() },
}));
vi.mock('../services/workflowService', () => ({ workflowService: { getPipelines: vi.fn() } }));
vi.mock('../services/driftService', () => ({ driftService: { listEvents: vi.fn() } }));

const GENERATIONS = {
  generations: [
    {
      id: 'gen-ok',
      projectId: 'proj-1',
      prompt: 'Stand up an S3 bucket for blog images',
      provider: 'aws',
      status: 'COMPLETED',
      createdAt: '2026-12-08T09:00:00Z',
    },
    {
      id: 'gen-bad',
      projectId: 'proj-1',
      prompt: 'Attach an IAM policy to the lambda',
      provider: 'aws',
      status: 'FAILED',
      createdAt: '2026-12-09T09:00:00Z',
    },
  ],
};

function renderDashboard() {
  return render(
    <MemoryRouter initialEntries={['/dashboard']}>
      <DashboardPage />
    </MemoryRouter>,
  );
}

/** Renders inside real <Routes> so navigation clicks land on observable probes. */
function renderDashboardWithProbes() {
  return render(
    <MemoryRouter initialEntries={['/dashboard']}>
      <Routes>
        <Route path="/dashboard" element={<DashboardPage />} />
        <Route path="/pipelines/:id" element={<div data-testid="run-detail-probe" />} />
        <Route path="/settings/billing" element={<div data-testid="billing-page-probe" />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Atlas Infra' } as any });
  useProjectStore.setState({ currentProjectId: 'proj-1' });

  (generationService.listGenerations as any).mockResolvedValue(GENERATIONS);
  (deploymentService.listDeployments as any).mockResolvedValue([]);
  (projectService.listProjects as any).mockResolvedValue([{ id: 'proj-1' }]);
  // P3.1 attention-strip feeds: calm defaults (zero counts) unless a test poses otherwise.
  (workflowService.getPipelines as any).mockResolvedValue({ success: true, data: { sessions: [], total: 0 } });
  (driftService.listEvents as any).mockResolvedValue({ items: [], total: 0 });
});

describe('billing honesty', () => {
  it('shows a calm empty state — never an error chip — when billing rejects', async () => {
    (billingService.getBillingInfo as any).mockRejectedValue(new Error('Request failed: 404 Not Found'));

    renderDashboard();

    const empty = await screen.findByTestId('billing-empty-state');
    expect(empty).toHaveTextContent('Billing not set up for this project yet');
    expect(screen.queryByText(/404/)).not.toBeInTheDocument();
    expect(document.querySelector('[data-testid="billing-error-chip"]')).toBeNull();
    // A missing subscription is not a malfunction: no alarming toast either.
    expect(toast.error).not.toHaveBeenCalled();
    // P3.1 compact state: one calm line + a direct link, never a reserved card slot.
    expect(screen.getByTestId('manage-billing-link')).toBeInTheDocument();
    expect(screen.queryByTestId('usage-plan-card')).not.toBeInTheDocument();
  });

  it('still renders usage when billing succeeds', async () => {
    (billingService.getBillingInfo as any).mockResolvedValue({
      plan: 'Free',
      usage: { generations: { current: 3, limit: 10 }, deployments: { current: 1, limit: 5 } },
    });

    renderDashboardWithProbes();
    expect(await screen.findByTestId('usage-plan-card')).toBeInTheDocument();
    expect(screen.getByTestId('usage-bar-generations')).toBeInTheDocument();
    expect(screen.getByTestId('usage-bar-deployments')).toBeInTheDocument();
    expect(screen.queryByTestId('billing-empty-state')).not.toBeInTheDocument();

    // P3.1: the combined card carries a working Manage billing action.
    const user = userEvent.setup();
    await user.click(screen.getByTestId('manage-billing-button'));
    expect(await screen.findByTestId('billing-page-probe')).toBeInTheDocument();
  });
});

describe('metric cards are doorways', () => {
  it('wraps every stat tile in a link to a real destination', async () => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    renderDashboard();

    await screen.findAllByTestId('dashboard-stats-card');
    const links = screen.getAllByTestId('dashboard-stat-link');
    expect(links).toHaveLength(3);

    const hrefs = links.map((link) => link.getAttribute('href'));
    expect(hrefs).toEqual(['/pipelines', '/deployments', '/pipelines?sort=newest']);
    links.forEach((link) => expect(link.getAttribute('aria-label')).toBeTruthy());
  });

  // P0.4: the tile count must reflect the FULL list, not the 5-row display slice.
  it('counts ALL generations when the API returns more than five', async () => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    (generationService.listGenerations as any).mockResolvedValue({
      generations: Array.from({ length: 7 }, (_, i) => ({
        id: `gen-${i}`,
        projectId: 'proj-1',
        prompt: `Prompt number ${i}`,
        provider: 'aws',
        status: 'COMPLETED',
        createdAt: '2026-12-08T09:00:00Z',
      })),
    });
    renderDashboard();

    const card = await screen.findByText('Runs').then((el) =>
      el.closest('[data-testid="dashboard-stats-card"]'),
    );
    expect(card).not.toBeNull();
    expect(card).toHaveTextContent('7');
    // Display list stays capped at five rows; only the COUNT is honest.
    const rows = screen.queryAllByTestId(/^recent-generation-row-/);
    expect(rows.length).toBeLessThanOrEqual(5);
  });
});

describe('recent generations lead with the outcome', () => {
  it('puts the status badge first, then the request, then a muted timestamp', async () => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    renderDashboard();

    const row = await screen.findByTestId('recent-generation-row-gen-bad');
    const cells = within(row).getAllByRole('cell');
    expect(cells[0]).toHaveTextContent('FAILED');
    expect(within(cells[0]).getByTestId('generation-status-badge-gen-bad')).toBeInTheDocument();
    expect(cells[1]).toHaveTextContent('Attach an IAM policy to the lambda');
    expect(cells[2]).toHaveTextContent(/Dec/u);
  });

  it('offers a working Retry only for failed generations', async () => {
    const user = userEvent.setup();
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    (generationService.retryGeneration as any).mockResolvedValue({ id: 'gen-bad' });
    renderDashboard();

    await screen.findByTestId('recent-generation-row-gen-bad');
    expect(screen.getByTestId('retry-generation-button-gen-bad')).toBeEnabled();
    expect(screen.queryByTestId('retry-generation-button-gen-ok')).not.toBeInTheDocument();

    await user.click(screen.getByTestId('retry-generation-button-gen-bad'));
    expect(generationService.retryGeneration).toHaveBeenCalledWith('proj-1', 'gen-bad');
  });
});

// ---------------------------------------------------------------------------
// P3.1 \u2014 "what needs me?" attention-first hierarchy
// ---------------------------------------------------------------------------

describe('needs-attention strip', () => {
  it('hides the needs-attention strip when every count is zero', async () => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    renderDashboard();

    await screen.findAllByTestId('dashboard-stats-card');
    // Counts settle after the effects resolve; give the tiles a beat first.
    await screen.findByText('Runs');
    expect(screen.queryByTestId('needs-attention-strip')).not.toBeInTheDocument();
  });

  it('shows honest counts and filtered-surface links', async () => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    (generationService.listGenerations as any).mockResolvedValue({
      generations: Array.from({ length: 6 }, (_, i) => ({
        id: `gen-${i}`,
        projectId: 'proj-1',
        prompt: `Prompt number ${i}`,
        provider: 'aws',
        status: 'COMPLETED',
        createdAt: '2026-12-08T09:00:00Z',
      })),
    });
    // The bucket predicate must include PAUSED and exclude COMPLETED.
    (workflowService.getPipelines as any).mockResolvedValue({
      success: true,
      data: {
        sessions: [
          { id: 's1', status: 'HUMAN_REVIEW' },
          { id: 's2', status: 'CLARIFY' },
          { id: 's3', status: 'PAUSED' },
          { id: 's4', status: 'COMPLETED' },
        ],
        total: 4,
      },
    });
    (driftService.listEvents as any).mockResolvedValue({ items: [], total: 2 });
    // Failed LAST \u2014 proves the count comes from the FULL list, not the 5-row slice.
    (deploymentService.listDeployments as any).mockResolvedValue(
      ['Success', 'Running', 'Success', 'Success', 'Success', 'Failed'].map((status, i) => ({
        id: `dep-${i}`,
        status,
        provider: 'aws',
        createdAt: '2026-12-08T09:00:00Z',
      })),
    );

    renderDashboard();

    const strip = await screen.findByTestId('needs-attention-strip');
    const chips = within(strip).getAllByRole('link');
    expect(chips).toHaveLength(3);
    expect(chips.map((chip) => chip.getAttribute('data-testid'))).toEqual([
      'attention-chip-runs',
      'attention-chip-drift',
      'attention-chip-deployments',
    ]);
    expect(within(chips[0]).getByText('3')).toBeInTheDocument();
    expect(within(chips[1]).getByText('2')).toBeInTheDocument();
    expect(within(chips[2]).getByText('1')).toBeInTheDocument();
    expect(chips.map((chip) => chip.getAttribute('href'))).toEqual([
      '/pipelines?status=awaiting_human',
      '/drift-inbox',
      '/deployments',
    ]);

    // The Runs tile stays honest about totals while the table keeps its cap.
    const runsCard = screen.getByText('Runs').closest('[data-testid="dashboard-stats-card"]');
    expect(runsCard).toHaveTextContent('6');
    const rows = screen.queryAllByTestId(/^recent-generation-row-/);
    expect(rows.length).toBeLessThanOrEqual(5);
  });
});

describe('View deep-links to the run detail', () => {
  it('lands on /pipelines/:id, never on the generator', async () => {
    const user = userEvent.setup();
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    renderDashboardWithProbes();

    await screen.findByTestId('view-code-button-gen-bad');
    await user.click(screen.getByTestId('view-code-button-gen-bad'));

    expect(await screen.findByTestId('run-detail-probe')).toBeInTheDocument();
  });
});
