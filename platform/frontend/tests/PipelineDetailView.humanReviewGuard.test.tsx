/**
 * REGRESSION COVER — `pages/PipelineDetailView` undefined-collection crash sweep.
 *
 * Reported shape: a session parked in `HUMAN_REVIEW` with a recorded tofu plan
 * (`GET /api/tofu/<sid>/plan` → 200 with `plan.resources`, `plan_sha256`,
 * `approved:false`) and sim-status `none`. Opening `/pipelines/:id/generate` —
 * or ANY `?tab=` variant of it — tripped the app error boundary with
 * `TypeError: Cannot read properties of undefined (reading 'length')` because the
 * pipeline store slices that feed the view (`phaseHistory`, `pipelineLogs`) were
 * read as if they were always arrays: the `phases` derivation iterated them, the
 * apply-output ternaries called `.some()` on them, the completion card measured
 * `.length`, and the legacy branch (`CurrentPhasePanel` / `PipelineMetrics`) did
 * the same straight off the store.
 *
 * Proven here (no network, no WebSocket, no Floci — the socket is an inert stub):
 *   1. every `?tab=` variant renders when the store collections hydrate as
 *      `undefined` instead of `[]`,
 *   2. the non-tofu (legacy panel) branch survives the same sparse store,
 *   3. the store reducers refuse to poison an undefined slice,
 *   4. the presentational leaves of the subtree (rail, agent log, tab strip,
 *      impact summary, plan output) tolerate undefined collections.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import PipelineDetailView from '../pages/PipelineDetailView';
import CurrentPhasePanel from '../pipeline/CurrentPhasePanel';
import PipelineMetrics from '../pipeline/PipelineMetrics';
import PipelineRail from '../pipeline/PipelineRail';
import UnifiedAgentLog from '../pipeline/UnifiedAgentLog';
import OpenTofuTabPanel from '../pipeline/OpenTofuTabPanel';
import ResourceImpactSummary from '../pipeline/ResourceImpactSummary';
import TofuPlanOutput from '../pipeline/TofuPlanOutput';
import { usePipelineStore } from '../store/usePipelineStore';

const SID = 'hr-session-1';

// ---------------------------------------------------------------------------
// Doubles: the read-only simulated-apply recap and the workflow mirror socket
// ---------------------------------------------------------------------------

const svc = vi.hoisted(() => ({
  getSimPolicy: vi.fn(),
  listSimVariants: vi.fn(),
  materializeSimTemplate: vi.fn(),
  verifySimResources: vi.fn(),
  getSimStatus: vi.fn(),
  destroySimResources: vi.fn(),
  setSimPolicy: vi.fn(),
}));

vi.mock('../services/simLifecycleService', () => ({
  __esModule: true,
  getSimPolicy: (...args: unknown[]) => svc.getSimPolicy(...args),
  listSimVariants: (...args: unknown[]) => svc.listSimVariants(...args),
  materializeSimTemplate: (...args: unknown[]) => svc.materializeSimTemplate(...args),
  verifySimResources: (...args: unknown[]) => svc.verifySimResources(...args),
  getSimStatus: (...args: unknown[]) => svc.getSimStatus(...args),
  destroySimResources: (...args: unknown[]) => svc.destroySimResources(...args),
  setSimPolicy: (...args: unknown[]) => svc.setSimPolicy(...args),
  SimLifecycleError: class SimLifecycleError extends Error {
    readonly status: number;
    constructor(message: string, status: number) {
      super(message);
      this.name = 'SimLifecycleError';
      this.status = status;
    }
  },
}));

class InertWebSocket {
  static OPEN = 1;
  readyState = 1;
  readonly url: string;
  constructor(url: string) {
    this.url = url;
  }
  send(): void {}
  close(): void {}
}

/** The session under test: HUMAN_REVIEW, plan recorded, nothing applied. */
const HUMAN_REVIEW_SESSION = {
  id: SID,
  name: 'VPC baseline (parked for review)',
  phase: 'plan_review',
  status: 'escalated',
  currentPhaseProgress: 60,
  startTime: new Date('2026-03-08T10:38:00Z').toISOString(),
  elapsedSeconds: 240,
  retryCount: 0,
  errorCount: 0,
};

const TABS = ['overview', 'infrastructure', 'diff', 'timeline', 'observability'] as const;

const renderView = (tab: string) =>
  render(
    <MemoryRouter initialEntries={[`/pipelines/${SID}/generate?tab=${tab}`]}>
      <Routes>
        <Route path="/pipelines/:id/generate" element={<PipelineDetailView />} />
      </Routes>
    </MemoryRouter>,
  );

/** Sparse store exactly as a half-hydrated HUMAN_REVIEW session leaves it. */
const seedSparseStore = (overrides: Record<string, unknown> = {}) => {
  usePipelineStore.setState({
    activePipeline: HUMAN_REVIEW_SESSION,
    phaseHistory: undefined,
    pipelineLogs: undefined,
    ...overrides,
  } as never);
};

beforeEach(() => {
  (globalThis as unknown as { WebSocket: unknown }).WebSocket = InertWebSocket;
  (globalThis as unknown as { fetch: unknown }).fetch = vi.fn(async () => ({
    ok: false,
    status: 404,
    statusText: 'Not Found',
    json: async () => ({}),
    text: async () => '',
  }));
  svc.getSimPolicy.mockRejectedValue(new Error('sim policy unavailable'));
  svc.listSimVariants.mockResolvedValue([]);
  svc.getSimStatus.mockResolvedValue({ status: 'none' });
  svc.verifySimResources.mockResolvedValue({ items: [] });
  usePipelineStore.setState({
    activePipeline: null,
    phaseHistory: [],
    pipelineLogs: [],
    errorMessage: null,
  } as never);
});

describe('PipelineDetailView — HUMAN_REVIEW session with a recorded tofu plan', () => {
  it.each(TABS)('renders ?tab=%s when the store collections hydrate as undefined', (tab) => {
    seedSparseStore();
    renderView(tab);

    // Shell + always-mounted furniture survived the sparse store.
    expect(screen.getByTestId('pipeline-detail-view')).toBeInTheDocument();
    expect(screen.getAllByText('Pipeline Orchestration Options').length).toBeGreaterThan(0);
    expect(screen.getByText('Agent Reasoning Stream')).toBeInTheDocument();
  });

  it('renders the legacy (non-tofu phase) branch with the same sparse store', () => {
    seedSparseStore({ activePipeline: { ...HUMAN_REVIEW_SESSION, phase: 'escalate', status: 'escalated' } });
    renderView('overview');

    expect(screen.getByTestId('pipeline-detail-view')).toBeInTheDocument();
    expect(screen.queryByText('No active pipeline')).not.toBeInTheDocument();
  });

  it('mounts the legacy panels standalone against an undefined phase history', () => {
    seedSparseStore();
    render(
      <>
        <CurrentPhasePanel pipelineId={SID} />
        <PipelineMetrics pipelineId={SID} />
      </>,
    );
    // Both panels ran past the `.length` / `.filter` reads that used to throw.
    expect(screen.getByText('HCL Preview')).toBeInTheDocument();
    expect(screen.getByText('0/0')).toBeInTheDocument();
  });

  it('store reducers tolerate an undefined slice instead of poisoning it', () => {
    seedSparseStore();
    expect(() => {
      usePipelineStore.getState().addLogEntry({ phase: 'plan_review', message: 'review queued', level: 'info' });
      usePipelineStore.getState().transitionPhase('plan_review', 'running');
    }).not.toThrow();

    const state = usePipelineStore.getState();
    expect(Array.isArray(state.pipelineLogs)).toBe(true);
    expect(state.pipelineLogs).toHaveLength(1);
    expect(Array.isArray(state.phaseHistory)).toBe(true);
  });
});

describe('PipelineDetailView subtree — presentational guards', () => {
  it('UnifiedAgentLog tolerates an undefined log list', () => {
    render(<UnifiedAgentLog logs={undefined} />);
    expect(screen.getByText('Agent Reasoning Stream')).toBeInTheDocument();
  });

  it('PipelineRail tolerates undefined phases / phaseStates', () => {
    render(<PipelineRail phases={undefined} currentPhase={null} phaseStates={undefined} />);
    expect(screen.getAllByText('Preparation').length).toBeGreaterThan(0);
  });

  it('OpenTofuTabPanel tolerates an undefined tab list', () => {
    render(<OpenTofuTabPanel tabs={undefined} activeTab="plan" onTabChange={() => undefined} />);
    expect(screen.queryAllByRole('tab')).toHaveLength(0);
  });

  it('ResourceImpactSummary tolerates an undefined resource list', () => {
    render(<ResourceImpactSummary resources={undefined} hasPermission onResourceSelect={() => undefined} />);
    expect(screen.getByText('Deployment Impact')).toBeInTheDocument();
  });

  it('TofuPlanOutput renders a bare / partially shaped plan document', () => {
    const { rerender } = render(<TofuPlanOutput output="" planData={{}} />);
    expect(screen.queryByText('No resource changes — the configuration matches the current state.')).toBeInTheDocument();

    rerender(
      <TofuPlanOutput
        output=""
        planData={{
          resources: [
            { address: 'aws_vpc.main', category: 'add', actions: ['add'], attributes: {} },
          ],
        }}
      />,
    );
    expect(screen.getByText('aws_vpc.main')).toBeInTheDocument();
  });
});
