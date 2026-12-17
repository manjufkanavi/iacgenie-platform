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
vi.mock('../services/driftService', () => ({ driftService: { listEvents: vi.fn(), getSummary: vi.fn() } }));

const ZERO_SUMMARY = {
  total: 0,
  severity_counts: { low: 0, medium: 0, high: 0, critical: 0 },
  status_counts: { open: 0, acknowledged: 0, snoozed: 0, resolved: 0, accepted: 0 },
  awaiting_approval_count: 0,
  fixes_applied_this_week: 0,
};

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
        <Route path="/deployments" element={<div data-testid="deployments-probe" />} />
        <Route path="/settings/billing" element={<div data-testid="billing-page-probe" />} />
        <Route path="/generator" element={<div data-testid="generator-probe" />} />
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
  (driftService.getSummary as any).mockResolvedValue(ZERO_SUMMARY);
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
    // Dashboard redesign: four KPI tiles; three are doorways (Runs, Deployments,
    // Open Drift). "Avg Generation Time" stays inert — it has no destination page.
    expect(links).toHaveLength(3);

    const hrefs = links.map((link) => link.getAttribute('href'));
    expect(hrefs).toEqual(['/pipelines', '/deployments', '/drift']);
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

  // UX-R7 — the tile's visible number animates, but the doorway announces the
  // VERIFIED total: the aria-label must never carry an in-flight count-up value.
  it('announces the verified total in the stat-link aria-label', async () => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    renderDashboard();

    // The row renders only once loadGenerations settles; generationTotal is
    // committed in the same batch, so the aria-label is final by then.
    await screen.findByTestId('recent-generation-row-gen-ok');
    const [runsLink] = screen.getAllByTestId('dashboard-stat-link');
    expect(runsLink).toHaveAttribute('aria-label', 'Runs: 2 — open details');
  });
});

describe('recent generations lead with the outcome', () => {
  it('puts the status badge first, then the request, then a muted timestamp', async () => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    renderDashboard();

    const row = await screen.findByTestId('recent-generation-row-gen-bad');
    const cells = within(row).getAllByRole('cell');
    expect(cells[0]).toHaveTextContent('Failed');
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
  it('shows a calm all-clear line when every count is zero', async () => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    renderDashboard();

    await screen.findAllByTestId('dashboard-stats-card');
    // Counts settle after the effects resolve; give the tiles a beat first.
    await screen.findByText('Runs');
    const strip = await screen.findByTestId('needs-attention-strip');
    expect(screen.getByTestId('attention-all-clear')).toHaveTextContent('All clear - nothing needs your attention');
    expect(within(strip).queryAllByRole('link')).toHaveLength(0);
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
    // Redesign adds a "View all ->" header link; only count the attention chips.
    const chips = within(strip)
      .getAllByRole('link')
      .filter((el) => String(el.getAttribute('data-testid')).startsWith('attention-chip-'));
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
      '/drift?stage=needs-me',
      '/deployments',
    ]);

    // The Runs tile stays honest about totals while the table keeps its cap.
    const runsCard = screen.getByText('Runs').closest('[data-testid="dashboard-stats-card"]');
    expect(runsCard).toHaveTextContent('6');
    const rows = screen.queryAllByTestId(/^recent-generation-row-/);
    expect(rows.length).toBeLessThanOrEqual(5);
  });

  it('shows the awaiting-approval chip only when proposals wait (T8)', async () => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
    (driftService.getSummary as any).mockResolvedValue({ ...ZERO_SUMMARY, awaiting_approval_count: 3 });

    renderDashboard();

    const strip = await screen.findByTestId('needs-attention-strip');
    const chip = within(strip).getByTestId('attention-chip-awaiting-approval');
    expect(chip).toHaveAttribute('href', '/drift?stage=needs-me');
    expect(within(chip).getByText('3')).toBeInTheDocument();
    // Sibling chips stay absent: every chip is gated on its own verified count.
    expect(within(strip).queryByTestId('attention-chip-drift')).toBeNull();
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

// ---------------------------------------------------------------------------
// UX2 — KPI trend context; retired "Last Run" tile lives on as a header line.
// Fixtures use Date.now()-relative timestamps so the assertions never depend
// on wall-clock drift against the fixed 2026-12-08 GENERATIONS fixture.
// ---------------------------------------------------------------------------
describe('KPI trend context (UX2)', () => {
  beforeEach(() => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
  });

  it('shows "+1 this week" under the Runs tile for a generation created yesterday', async () => {
    (generationService.listGenerations as any).mockResolvedValue({
      generations: [{
        id: 'gen-recent',
        projectId: 'proj-1',
        prompt: 'Fresh run',
        provider: 'aws',
        status: 'COMPLETED',
        createdAt: new Date(Date.now() - 86_400_000).toISOString(),
      }],
    });
    renderDashboard();

    // Wait for the load to settle, then the weekly delta must be visible.
    await screen.findByTestId('recent-generation-row-gen-recent');
    expect(screen.getByText('+1 this week')).toBeInTheDocument();
  });

  it('omits the weekly delta entirely when nothing ran in the last 7 days', async () => {
    (generationService.listGenerations as any).mockResolvedValue({
      generations: [{
        id: 'gen-old',
        projectId: 'proj-1',
        prompt: 'Ancient run',
        provider: 'aws',
        status: 'COMPLETED',
        createdAt: '2020-01-01T00:00:00Z',
      }],
    });
    renderDashboard();

    // Row rendered => loadGenerations has settled and setRunsThisWeek(0) applied.
    await screen.findByTestId('recent-generation-row-gen-old');
    expect(screen.queryByText(/^\+\d+ this week$/)).not.toBeInTheDocument();
  });

  it('shows "none yet" under the Deployments tile when there are no deployments', async () => {
    renderDashboard();

    // Default fixture: listDeployments resolves []. Loading finishes => "none yet".
    expect(await screen.findByText('none yet')).toBeInTheDocument();
  });

  it('shows a "last:" stamp under the Deployments tile for a recent deployment', async () => {
    (deploymentService.listDeployments as any).mockResolvedValue([{
      id: 'dep-1',
      userId: 'user-1',
      projectId: 'proj-1',
      generationId: 'gen-ok',
      provider: 'aws',
      region: 'us-east-1',
      credentialsId: 'cred-1',
      status: 'Active',
      logs: [],
      outputs: {},
      createdAt: new Date(Date.now() - 86_400_000).toISOString(),
      updatedAt: new Date().toISOString(),
    }]);
    renderDashboard();

    // The exact day label depends on wall clock, so assert the prefix only.
    expect(await screen.findByText(/^last: /)).toBeInTheDocument();
    expect(screen.queryByText('none yet')).not.toBeInTheDocument();
  });

  it('shows the header "Last activity" line once any generation exists', async () => {
    renderDashboard();

    const line = await screen.findByTestId('dashboard-last-activity');
    expect(line).toHaveTextContent('Last activity');
  });

  it('hides the "Last activity" line when the generations list is empty (Never)', async () => {
    (generationService.listGenerations as any).mockResolvedValue({ generations: [] });
    renderDashboard();

    // The empty states render ONLY after the generations load settles,
    // so asserting absence here cannot race the async state update.
    // UX13: 'No runs yet' text now duplicates across the desktop/mobile views
    // (jsdom ignores `hidden`), so the settlement wait targets the mobile
    // list testid instead — identical timing guarantee, no weakened assertion.
    await screen.findByTestId('recent-runs-mobile-list');
    expect(screen.queryByTestId('dashboard-last-activity')).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// UX11 — freshness: an honest "Updated …" line once a fetch settles, plus a
// live in-progress indicator counted from the FULL generations list using the
// same bucket predicate as the Runs board. The default GENERATIONS fixture
// (COMPLETED + FAILED) must NOT trip the indicator; IN_PROGRESS must.
// ---------------------------------------------------------------------------
describe('freshness line and in-progress indicator (UX11)', () => {
  beforeEach(() => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
  });

  it('shows the "Updated just now" line once a fetch has settled', async () => {
    renderDashboard();

    // lastLoadedAt only flips after the first settlement — wait for the line.
    const line = await screen.findByTestId('dashboard-updated-at');
    expect(line).toHaveTextContent(/^Updated just now$/);
  });

  it('omits the in-progress line when no generation is running', async () => {
    renderDashboard();

    // Default fixture: COMPLETED + FAILED. Wait for settlement via the
    // freshness line before asserting absence (no race with async state).
    await screen.findByTestId('dashboard-updated-at');
    expect(screen.queryByTestId('dashboard-in-progress')).not.toBeInTheDocument();
  });

  it('shows "1 run in progress…" (singular) for a single IN_PROGRESS generation', async () => {
    (generationService.listGenerations as any).mockResolvedValue({
      generations: [
        ...GENERATIONS.generations,
        {
          id: 'gen-running',
          projectId: 'proj-1',
          prompt: 'Provision a VPC for batch jobs',
          provider: 'aws',
          status: 'IN_PROGRESS',
          createdAt: '2026-12-10T09:00:00Z',
        },
      ],
    });
    renderDashboard();

    await screen.findByTestId('recent-generation-row-gen-running');
    const indicator = screen.getByTestId('dashboard-in-progress');
    expect(indicator).toHaveTextContent('1 run in progress…');
    expect(indicator).not.toHaveTextContent('runs');
  });

  it('shows "2 runs in progress…" (plural) for two running generations', async () => {
    (generationService.listGenerations as any).mockResolvedValue({
      generations: [
        ...GENERATIONS.generations,
        {
          id: 'gen-running-1',
          projectId: 'proj-1',
          prompt: 'Provision a VPC for batch jobs',
          provider: 'aws',
          status: 'IN_PROGRESS',
          createdAt: '2026-12-10T09:00:00Z',
        },
        {
          id: 'gen-queued',
          projectId: 'proj-1',
          prompt: 'Attach a firewall rule',
          provider: 'aws',
          status: 'QUEUED',
          createdAt: '2026-12-10T10:00:00Z',
        },
      ],
    });
    renderDashboard();

    await screen.findByTestId('recent-generation-row-gen-running-1');
    const indicator = screen.getByTestId('dashboard-in-progress');
    expect(indicator).toHaveTextContent('2 runs in progress…');
  });
});

// ---------------------------------------------------------------------------
// UX6 — state-matched row actions on Recent Runs. Each run status bucket gets
// the ONE action that matches its state; View stays on every row. jsdom renders
// hidden nodes, so all assertions here are desktop testids from this card.
// ---------------------------------------------------------------------------
describe('state-matched row actions', () => {
  beforeEach(() => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
  });

  it('offers Review for HUMAN_REVIEW rows and clicks through to /pipelines/:id', async () => {
    const user = userEvent.setup();
    (generationService.listGenerations as any).mockResolvedValue({
      generations: [{
        id: 'gen-review',
        projectId: 'proj-1',
        prompt: 'Review-bound run',
        provider: 'aws',
        status: 'HUMAN_REVIEW',
        createdAt: '2026-12-08T09:00:00Z',
      }],
    });
    renderDashboardWithProbes();

    await screen.findByTestId('recent-generation-row-gen-review');
    expect(screen.getByTestId('review-generation-button-gen-review')).toBeInTheDocument();
    // No Retry/Deploy/running-label for a row awaiting human review.
    expect(screen.queryByTestId('retry-generation-button-gen-review')).not.toBeInTheDocument();
    expect(screen.queryByTestId('deploy-generation-button-gen-review')).not.toBeInTheDocument();
    expect(screen.queryByTestId('row-running-label-gen-review')).not.toBeInTheDocument();

    await user.click(screen.getByTestId('review-generation-button-gen-review'));
    expect(await screen.findByTestId('run-detail-probe')).toBeInTheDocument();
  });

  it('offers Deploy for COMPLETED rows and never Retry', async () => {
    (generationService.listGenerations as any).mockResolvedValue({
      generations: [{
        id: 'gen-done',
        projectId: 'proj-1',
        prompt: 'Finished run',
        provider: 'aws',
        status: 'COMPLETED',
        createdAt: '2026-12-08T09:00:00Z',
      }],
    });
    renderDashboard();

    await screen.findByTestId('recent-generation-row-gen-done');
    expect(screen.getByTestId('deploy-generation-button-gen-done')).toBeInTheDocument();
    expect(screen.queryByTestId('retry-generation-button-gen-done')).not.toBeInTheDocument();
    expect(screen.queryByTestId('review-generation-button-gen-done')).not.toBeInTheDocument();
    expect(screen.queryByTestId('row-running-label-gen-done')).not.toBeInTheDocument();
  });

  it('Deploy navigates to /deployments, where the creation flow lives', async () => {
    const user = userEvent.setup();
    (generationService.listGenerations as any).mockResolvedValue({
      generations: [{
        id: 'gen-done',
        projectId: 'proj-1',
        prompt: 'Finished run',
        provider: 'aws',
        status: 'COMPLETED',
        createdAt: '2026-12-08T09:00:00Z',
      }],
    });
    renderDashboardWithProbes();

    await screen.findByTestId('deploy-generation-button-gen-done');
    await user.click(screen.getByTestId('deploy-generation-button-gen-done'));
    expect(await screen.findByTestId('deployments-probe')).toBeInTheDocument();
  });

  it('shows only a muted Running… label for IN_PROGRESS rows — no action buttons besides View', async () => {
    (generationService.listGenerations as any).mockResolvedValue({
      generations: [{
        id: 'gen-live',
        projectId: 'proj-1',
        prompt: 'Live run',
        provider: 'aws',
        status: 'IN_PROGRESS',
        createdAt: '2026-12-08T09:00:00Z',
      }],
    });
    renderDashboard();

    await screen.findByTestId('recent-generation-row-gen-live');
    const label = screen.getByTestId('row-running-label-gen-live');
    expect(label).toHaveTextContent('Running…');
    expect(screen.queryByTestId('retry-generation-button-gen-live')).not.toBeInTheDocument();
    expect(screen.queryByTestId('deploy-generation-button-gen-live')).not.toBeInTheDocument();
    expect(screen.queryByTestId('review-generation-button-gen-live')).not.toBeInTheDocument();
    // View is still there for a running row.
    expect(screen.getByTestId('view-code-button-gen-live')).toBeInTheDocument();
  });

  it('keeps view-code-button-* on every row regardless of status', async () => {
    (generationService.listGenerations as any).mockResolvedValue({
      generations: [
        { id: 'gen-hr', projectId: 'proj-1', prompt: 'Review', provider: 'aws', status: 'HUMAN_REVIEW', createdAt: '2026-12-08T09:00:00Z' },
        { id: 'gen-cp', projectId: 'proj-1', prompt: 'Done', provider: 'aws', status: 'COMPLETED', createdAt: '2026-12-08T09:00:00Z' },
        { id: 'gen-run', projectId: 'proj-1', prompt: 'Live', provider: 'aws', status: 'IN_PROGRESS', createdAt: '2026-12-08T09:00:00Z' },
        { id: 'gen-fd', projectId: 'proj-1', prompt: 'Failed', provider: 'aws', status: 'FAILED', createdAt: '2026-12-08T09:00:00Z' },
      ],
    });
    renderDashboard();

    for (const id of ['gen-hr', 'gen-cp', 'gen-run', 'gen-fd']) {
      await screen.findByTestId(`view-code-button-${id}`);
    }
  });
});

// ---------------------------------------------------------------------------
// UX12 — ghost-row empty state for Recent Deployments: the empty branch shows
// placeholder rows mimicking the populated markup plus ONE honest CTA into the
// generator. Note: the ghost <ul> is aria-hidden but still in the DOM (jsdom
// ignores Tailwind opacity/pointer-events), so query ghosts by testid only.
describe('recent deployments ghost empty state (UX12)', () => {
  it('renders three ghost rows and one CTA when there are no deployments', async () => {
    // Default fixture: listDeployments resolves [].
    renderDashboard();

    const ghostBlock = await screen.findByTestId('deployments-ghost-empty');
    expect(ghostBlock).toHaveTextContent(
      'Deployments appear here once a generation succeeds. Yours will look like this:',
    );
    expect(screen.getAllByTestId('deployment-ghost-row')).toHaveLength(3);
    // ONE button only, per ticket.
    expect(within(ghostBlock).getAllByRole('button')).toHaveLength(1);
    expect(screen.getByTestId('deployments-empty-cta')).toBeInTheDocument();
  });

  it('CTA navigates to /generator', async () => {
    renderDashboardWithProbes();

    userEvent.setup().click(await screen.findByTestId('deployments-empty-cta'));

    expect(await screen.findByTestId('generator-probe')).toBeInTheDocument();
  });

  it('replaces the ghost block with real rows once a deployment exists', async () => {
    (deploymentService.listDeployments as any).mockResolvedValue([{
      id: 'dep-1',
      userId: 'user-1',
      projectId: 'proj-1',
      generationId: 'gen-ok',
      provider: 'aws',
      region: 'us-east-1',
      credentialsId: 'cred-1',
      status: 'Active',
      logs: [],
      outputs: {},
      createdAt: new Date(Date.now() - 86_400_000).toISOString(),
      updatedAt: new Date().toISOString(),
    }]);
    renderDashboard();

    // Real row renders (badge text humanized from 'Active') => load settled.
    await screen.findByText('Active');
    expect(screen.queryByTestId('deployments-ghost-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('deployment-ghost-row')).not.toBeInTheDocument();
    expect(screen.queryByTestId('deployments-empty-cta')).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// UX13 — mobile stacked cards for Recent Runs. jsdom ignores Tailwind `hidden`,
// so BOTH the desktop table and the mobile list render in these tests: query
// ONLY `mobile-`/card-prefixed testids here, never getByText — duplicated
// visible strings ('No runs yet', 'View', 'Start your first run') coexist in
// the DOM (the empty state renders TWO 'Start your first run' buttons, one per
// view; that duplication is accepted by design). Desktop table testids stay on
// <tr>/<td> controls only, proven collision-free by the suite staying green.
// ---------------------------------------------------------------------------
describe('mobile stacked cards (UX13)', () => {
  beforeEach(() => {
    (billingService.getBillingInfo as any).mockResolvedValue({ plan: 'Pro' });
  });

  it('renders one card per generation with status-matched actions', async () => {
    (generationService.listGenerations as any).mockResolvedValue({
      generations: [
        { id: 'gen-hr', projectId: 'proj-1', prompt: 'Review-bound run', provider: 'aws', status: 'HUMAN_REVIEW', createdAt: '2026-12-08T09:00:00Z' },
        { id: 'gen-done', projectId: 'proj-1', prompt: 'Finished run', provider: 'aws', status: 'COMPLETED', createdAt: '2026-12-08T09:00:00Z' },
        { id: 'gen-live', projectId: 'proj-1', prompt: 'Live run', provider: 'aws', status: 'IN_PROGRESS', createdAt: '2026-12-08T09:00:00Z' },
        { id: 'gen-fd', projectId: 'proj-1', prompt: 'Failed run', provider: 'aws', status: 'FAILED', createdAt: '2026-12-08T09:00:00Z' },
      ],
    });
    renderDashboard();

    expect(await screen.findByTestId('recent-runs-mobile-list')).toBeInTheDocument();
    for (const id of ['gen-hr', 'gen-done', 'gen-live', 'gen-fd']) {
      expect(screen.getByTestId(`recent-generation-card-${id}`)).toBeInTheDocument();
    }

    // HUMAN_REVIEW -> Review (+ View), nothing else.
    expect(screen.getByTestId('mobile-review-generation-button-gen-hr')).toBeInTheDocument();
    expect(screen.queryByTestId('mobile-retry-generation-button-gen-hr')).not.toBeInTheDocument();
    expect(screen.queryByTestId('mobile-deploy-generation-button-gen-hr')).not.toBeInTheDocument();
    expect(screen.queryByTestId('mobile-row-running-label-gen-hr')).not.toBeInTheDocument();

    // COMPLETED -> Deploy (+ View), nothing else.
    expect(screen.getByTestId('mobile-deploy-generation-button-gen-done')).toBeInTheDocument();
    expect(screen.queryByTestId('mobile-review-generation-button-gen-done')).not.toBeInTheDocument();
    expect(screen.queryByTestId('mobile-retry-generation-button-gen-done')).not.toBeInTheDocument();

    // IN_PROGRESS -> muted Running… label (+ View), no action buttons.
    expect(screen.getByTestId('mobile-row-running-label-gen-live')).toHaveTextContent('Running…');
    expect(screen.queryByTestId('mobile-review-generation-button-gen-live')).not.toBeInTheDocument();
    expect(screen.queryByTestId('mobile-retry-generation-button-gen-live')).not.toBeInTheDocument();
    expect(screen.queryByTestId('mobile-deploy-generation-button-gen-live')).not.toBeInTheDocument();

    // FAILED -> Retry (+ View), nothing else.
    expect(screen.getByTestId('mobile-retry-generation-button-gen-fd')).toBeInTheDocument();
    expect(screen.queryByTestId('mobile-review-generation-button-gen-fd')).not.toBeInTheDocument();
    expect(screen.queryByTestId('mobile-deploy-generation-button-gen-fd')).not.toBeInTheDocument();

    // View stays on EVERY mobile card regardless of status.
    for (const id of ['gen-hr', 'gen-done', 'gen-live', 'gen-fd']) {
      expect(screen.getByTestId(`mobile-view-code-button-${id}`)).toBeInTheDocument();
    }

    // Humanized status badge text on the mobile cards.
    expect(screen.getByTestId('mobile-generation-status-badge-gen-fd')).toHaveTextContent('Failed');
    expect(screen.getByTestId('mobile-generation-status-badge-gen-done')).toHaveTextContent('Completed');
  });

  it('mobile View deep-links to /pipelines/:id, never the generator', async () => {
    const user = userEvent.setup();
    renderDashboardWithProbes();

    await screen.findByTestId('mobile-view-code-button-gen-bad');
    await user.click(screen.getByTestId('mobile-view-code-button-gen-bad'));

    expect(await screen.findByTestId('run-detail-probe')).toBeInTheDocument();
  });

  it('mobile Retry calls retryGeneration for the failed generation', async () => {
    const user = userEvent.setup();
    (generationService.retryGeneration as any).mockResolvedValue({ id: 'gen-bad' });
    renderDashboard();

    await screen.findByTestId('mobile-retry-generation-button-gen-bad');
    await user.click(screen.getByTestId('mobile-retry-generation-button-gen-bad'));

    expect(generationService.retryGeneration).toHaveBeenCalledWith('proj-1', 'gen-bad');
  });

  it('shows the same empty state inside the mobile list when there are no runs', async () => {
    (generationService.listGenerations as any).mockResolvedValue({ generations: [] });
    renderDashboard();

    // Wait for settlement via the freshness line (duplicated texts like
    // 'No runs yet' must never be queried by text — see header comment).
    await screen.findByTestId('dashboard-updated-at');
    const list = screen.getByTestId('recent-runs-mobile-list');
    expect(list).toBeInTheDocument();
    // ONE action inside the mobile list (scoped — the desktop empty row has its
    // own duplicate 'Start your first run' button in jsdom).
    expect(within(list).getAllByRole('button')).toHaveLength(1);
    // No cards, only the EmptyState branch.
    expect(screen.queryByTestId(/^recent-generation-card-/)).not.toBeInTheDocument();
  });
});
