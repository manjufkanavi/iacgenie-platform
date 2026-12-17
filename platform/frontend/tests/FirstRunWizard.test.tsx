// SPDX-License-Identifier: MPL-2.0
/**
 * U1.1 — first-run wizard + dashboard primary CTA.
 * Covers step order, inline project creation, honest model-probe copy,
 * persisted dismissal, auto-open rules and the billing-upsell suppression.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import FirstRunWizard from '../components/FirstRunWizard';
import DashboardPage from '../pages/DashboardPage';
import {
  FIRST_RUN_STORAGE_KEY,
  isFirstRunCompleted,
  markFirstRunCompleted,
  readFirstRunState,
  resetFirstRun,
} from '../components/firstRunState';

const { upsellOverride } = vi.hoisted(() => ({ upsellOverride: { value: undefined as boolean | undefined } }));

// Mutable so a test can pose as "nothing selected yet" (brand-new account).
const mockCtx = vi.hoisted(() => ({ selection: { currentProjectId: 'proj-1' as string | null } }));

const projectSnapshot = () => ({
  currentProjectId: mockCtx.selection.currentProjectId,
  currentProject: mockCtx.selection.currentProjectId
    ? { id: mockCtx.selection.currentProjectId, name: 'demo' }
    : null,
});

vi.mock('../store/useAppStore', () => ({
  useAppStore: (selector?: (state: { currentProject: unknown; modelConfigs: unknown[] }) => unknown) => {
    const snapshot = { currentProject: projectSnapshot().currentProject, modelConfigs: [] as unknown[] };
    return selector ? selector(snapshot) : snapshot;
  },
}));

vi.mock('../store/useProjectStore', () => ({
  // Supports both `useProjectStore(selector)` and the bare `useProjectStore()`.
  useProjectStore: (selector?: (state: ReturnType<typeof projectSnapshot>) => unknown) => {
    const snapshot = projectSnapshot();
    return selector ? selector(snapshot) : snapshot;
  },
}));

const listProjects = vi.fn();
const createProject = vi.fn();
const listGenerations = vi.fn();
const listDeployments = vi.fn();
const getBillingInfo = vi.fn();
const getPipelines = vi.fn();
const listEvents = vi.fn();
const getSummary = vi.fn();

vi.mock('../services/projectService', () => ({
  projectService: {
    listProjects: (...args: unknown[]) => listProjects(...args),
    createProject: (...args: unknown[]) => createProject(...args),
  },
}));
vi.mock('../services/generationService', () => ({
  generationService: { listGenerations: (...args: unknown[]) => listGenerations(...args) },
}));
vi.mock('../services/deploymentService', () => ({
  deploymentService: { listDeployments: (...args: unknown[]) => listDeployments(...args) },
}));
vi.mock('../services/billingService', () => ({
  billingService: { getBillingInfo: (...args: unknown[]) => getBillingInfo(...args) },
}));
// P3.1 — DashboardPage now reads attention counts; keep them calm + deterministic.
vi.mock('../services/workflowService', () => ({
  workflowService: { getPipelines: (...args: unknown[]) => getPipelines(...args) },
}));
vi.mock('../services/driftService', () => ({
  // T8 — DashboardPage also reads the fleet summary for the awaiting-approval chip.
  driftService: {
    listEvents: (...args: unknown[]) => listEvents(...args),
    getSummary: (...args: unknown[]) => getSummary(...args),
  },
}));
vi.mock('react-hot-toast', () => ({ default: { error: vi.fn(), success: vi.fn() } }));

const probeModelHealth = vi.fn();
vi.mock('../services/llmHealth', async () => {
  const actual = await vi.importActual<typeof import('../services/llmHealth')>('../services/llmHealth');
  return {
    ...actual,
    probeModelHealth: (...args: unknown[]) => probeModelHealth(...args),
  };
});

vi.mock('../components/firstRunState', async () => {
  const actual = await vi.importActual<typeof import('../components/firstRunState')>('../components/firstRunState');
  return {
    ...actual,
    shouldShowBillingUpsell: (generations?: readonly { status?: string | null }[] | null) =>
      upsellOverride.value ?? actual.shouldShowBillingUpsell(generations),
  };
});

/** Realistic generation row (the table reads provider/prompt/createdAt). */
const makeGeneration = (id: string, status: string) => ({
  id,
  status,
  provider: 'aws',
  prompt: 'Ship a VPC',
  createdAt: '2026-12-01T10:00:00Z',
});

const renderWizard = (onClose = vi.fn()) =>
  render(
    <MemoryRouter>
      <FirstRunWizard isOpen onClose={onClose} />
    </MemoryRouter>
  );

const renderDashboard = () =>
  render(
    <MemoryRouter>
      <DashboardPage />
    </MemoryRouter>
  );

describe('components/FirstRunWizard', () => {
  beforeEach(() => {
    localStorage.clear();
    resetFirstRun();
    mockCtx.selection.currentProjectId = 'proj-1';
    upsellOverride.value = undefined;
    listProjects.mockReset().mockResolvedValue([]);
    createProject.mockReset().mockResolvedValue({ id: 'proj-new', name: 'payments' });
    listGenerations.mockReset().mockResolvedValue({ generations: [] });
    listDeployments.mockReset().mockResolvedValue([]);
    getBillingInfo.mockReset().mockResolvedValue({ plan: 'Free', usage: { generations: { current: 0, limit: 5 } } });
    getPipelines.mockReset().mockResolvedValue({ success: true, data: { sessions: [], total: 0 } });
    listEvents.mockReset().mockResolvedValue({ items: [], total: 0 });
    getSummary.mockReset().mockResolvedValue({ awaiting_approval_count: 0 });
    probeModelHealth.mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders the four steps in order and advances with Next', () => {
    renderWizard();

    expect(screen.getByTestId('first-run-wizard')).toBeInTheDocument();
    expect(screen.getByTestId('firstrun-step-project')).toBeInTheDocument();
    expect(screen.getByText('Create project')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('firstrun-next'));
    expect(screen.getByTestId('firstrun-step-connect-model')).toBeInTheDocument();
    expect(screen.getByText('Connect LLM')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('firstrun-next'));
    expect(screen.getByTestId('firstrun-step-first-generation')).toBeInTheDocument();
    expect(screen.getByText('First generation')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('firstrun-next'));
    expect(screen.getByTestId('firstrun-step-optional-integrations')).toBeInTheDocument();
    expect(screen.getByTestId('firstrun-finish')).toBeInTheDocument();
    expect(screen.queryByTestId('firstrun-next')).not.toBeInTheDocument();
  });

  it('shows four progress dots and walks Back again', () => {
    renderWizard();
    for (let index = 0; index < 4; index += 1) {
      expect(screen.getByTestId(`firstrun-dot-${index}`)).toBeInTheDocument();
    }
    fireEvent.click(screen.getByTestId('firstrun-back'));
    expect(screen.getByTestId('firstrun-back')).toBeDisabled();
  });

  it('creates the project inline through the shared project service', async () => {
    renderWizard();
    fireEvent.change(screen.getByTestId('firstrun-project-name'), { target: { value: 'payments' } });
    fireEvent.click(screen.getByTestId('firstrun-create-project'));

    await waitFor(() => expect(createProject).toHaveBeenCalledWith({ name: 'payments' }));
    await waitFor(() => expect(screen.getByTestId('firstrun-step-connect-model')).toBeInTheDocument());
  });

  it('reports provider failures honestly, with the endpoint and a fix hint', async () => {
    probeModelHealth.mockResolvedValue({
      ok: false,
      latencyMs: 4000,
      detail: 'Cannot reach http://127.0.0.1:8000/v1/models — connection refused',
      url: 'http://127.0.0.1:8000/v1/models',
    });
    renderWizard();

    fireEvent.click(screen.getByTestId('firstrun-next')); // -> Connect LLM
    expect(screen.getByTestId('firstrun-endpoint')).toHaveTextContent('http://127.0.0.1:8000/v1');

    fireEvent.click(screen.getByTestId('firstrun-test-connection'));
    await waitFor(() => expect(screen.getByTestId('firstrun-health-failure')).toBeInTheDocument());
    expect(screen.getByTestId('firstrun-health-failure')).toHaveTextContent('http://127.0.0.1:8000/v1/models');
    expect(screen.getByTestId('firstrun-health-failure')).toHaveTextContent(/start the local model server/i);
    expect(screen.queryByTestId('firstrun-health-success')).not.toBeInTheDocument();
  });

  it('celebrates a healthy probe', async () => {
    probeModelHealth.mockResolvedValue({ ok: true, latencyMs: 8, detail: 'Reached in 8ms', url: 'http://x/v1/models' });
    renderWizard();
    fireEvent.click(screen.getByTestId('firstrun-next'));
    fireEvent.click(screen.getByTestId('firstrun-test-connection'));

    await waitFor(() => expect(screen.getByTestId('firstrun-health-success')).toBeInTheDocument());
  });

  it('hands the generator a starter prompt', async () => {
    renderWizard();
    fireEvent.click(screen.getByTestId('firstrun-next'));
    fireEvent.click(screen.getByTestId('firstrun-next'));
    expect(screen.getByTestId('firstrun-starter-prompt').textContent).toBeTruthy();

    fireEvent.click(screen.getByTestId('firstrun-open-generator'));
    expect(localStorage.getItem('iacgenie.generator.starterPrompt.v1')).toBeTruthy();
  });

  it('persists the dismissal when the user skips', () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    const onClose = vi.fn();
    renderWizard(onClose);

    fireEvent.click(screen.getByTestId('firstrun-next'));
    fireEvent.click(screen.getByTestId('firstrun-skip'));

    expect(setItem).toHaveBeenCalledWith(
      FIRST_RUN_STORAGE_KEY,
      expect.stringContaining('"completedAt"')
    );
    const stored = JSON.parse(localStorage.getItem(FIRST_RUN_STORAGE_KEY) as string);
    expect(stored).toHaveProperty('completedAt');
    expect(Array.isArray(stored.stepsDone)).toBe(true);
    expect(isFirstRunCompleted()).toBe(true);
    expect(onClose).toHaveBeenCalled();
  });

  it('exports a reset that brings the tour back', () => {
    markFirstRunCompleted(['project']);
    expect(readFirstRunState()).not.toBeNull();
    resetFirstRun();
    expect(readFirstRunState()).toBeNull();
    expect(isFirstRunCompleted()).toBe(false);
  });
});

describe('DashboardPage onboarding CTAs', () => {
  beforeEach(() => {
    localStorage.clear();
    resetFirstRun();
    mockCtx.selection.currentProjectId = 'proj-1';
    upsellOverride.value = undefined;
    listProjects.mockReset().mockResolvedValue([]);
    createProject.mockReset();
    listGenerations.mockReset().mockResolvedValue({ generations: [] });
    listDeployments.mockReset().mockResolvedValue([]);
    getBillingInfo.mockReset().mockResolvedValue({ plan: 'Free', usage: {} });
    getPipelines.mockReset().mockResolvedValue({ success: true, data: { sessions: [], total: 0 } });
    listEvents.mockReset().mockResolvedValue({ items: [], total: 0 });
    getSummary.mockReset().mockResolvedValue({ awaiting_approval_count: 0 });
  });

  it('greets a brand-new account with the primary CTA and auto-opens the wizard', async () => {
    mockCtx.selection.currentProjectId = null;
    listProjects.mockResolvedValue([]);
    renderDashboard();

    await waitFor(() => expect(screen.getByTestId('dashboard-onboarding-hero')).toBeInTheDocument());
    expect(screen.getByTestId('dashboard-create-project-cta')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId('first-run-wizard')).toBeInTheDocument());
  });

  it('does not resurrect the wizard once dismissed while projects exist', async () => {
    markFirstRunCompleted(['project', 'connect-model']);
    listProjects.mockResolvedValue([{ id: 'proj-1', name: 'demo' }]);
    listGenerations.mockResolvedValue({ generations: [makeGeneration('g1', 'Completed')] });

    renderDashboard();

    await waitFor(() => expect(screen.getByTestId('dashboard-page')).toBeInTheDocument());
    expect(screen.queryByTestId('first-run-wizard')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dashboard-onboarding-hero')).not.toBeInTheDocument();
  });

  it('offers the secondary CTA while nothing has been generated yet', async () => {
    listProjects.mockResolvedValue([{ id: 'proj-1', name: 'demo' }]);
    listGenerations.mockResolvedValue({ generations: [] });

    renderDashboard();

    await waitFor(() => expect(screen.getByTestId('dashboard-first-generation-cta')).toBeInTheDocument());
    expect(screen.queryByTestId('upgrade-card')).not.toBeInTheDocument();
  });

  // UX3 regression: an IN_PROGRESS/HUMAN_REVIEW run means the user is past
  // first-run — the first-generation CTA must be hidden, not lying.
  it('hides the first-generation CTA once any generation exists (UX3)', async () => {
    listProjects.mockResolvedValue([{ id: 'proj-1', name: 'demo' }]);
    listGenerations.mockResolvedValue({ generations: [makeGeneration('g1', 'HUMAN_REVIEW')] });

    renderDashboard();

    await waitFor(() => expect(screen.getByTestId('recent-generations-table')).toBeInTheDocument());
    expect(screen.queryByTestId('dashboard-first-generation-cta')).not.toBeInTheDocument();
  });

  it('suppresses the Upgrade-to-Pro chip before the first success and shows it after', async () => {
    listProjects.mockResolvedValue([{ id: 'proj-1', name: 'demo' }]);

    listGenerations.mockResolvedValue({ generations: [makeGeneration('g1', 'Failed')] });
    const first = renderDashboard();
    await waitFor(() => expect(screen.getByTestId('recent-generations-table')).toBeInTheDocument());
    expect(screen.queryByTestId('upgrade-card')).not.toBeInTheDocument();
    first.unmount();

    listGenerations.mockResolvedValue({ generations: [makeGeneration('g2', 'Completed')] });
    renderDashboard();
    await waitFor(() => expect(screen.getByTestId('upgrade-card')).toBeInTheDocument());
    expect(screen.getByTestId('upgrade-pro-button')).toBeInTheDocument();
    // UX-R7 — the branded card carries its concrete value bullets.
    const bullets = screen.getByTestId('upgrade-value-bullets');
    expect(within(bullets).getAllByRole('listitem')).toHaveLength(3);
    expect(bullets).toHaveTextContent('Unlimited generations');
  });

  it('honours a mocked upsell predicate in both directions', async () => {
    listProjects.mockResolvedValue([{ id: 'proj-1', name: 'demo' }]);
    listGenerations.mockResolvedValue({ generations: [] });

    upsellOverride.value = true;
    const forced = renderDashboard();
    await waitFor(() => expect(screen.getByTestId('upgrade-card')).toBeInTheDocument());
    forced.unmount();

    upsellOverride.value = false;
    renderDashboard();
    await waitFor(() => expect(screen.getByTestId('recent-generations-table')).toBeInTheDocument());
    expect(screen.queryByTestId('upgrade-card')).not.toBeInTheDocument();
  });
});
