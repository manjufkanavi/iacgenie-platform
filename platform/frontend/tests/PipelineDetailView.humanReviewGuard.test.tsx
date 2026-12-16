// SPDX-License-Identifier: MPL-2.0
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
 *
 * ROUND 2 (below) adds the shapes b39c28a never covered and the two expressions
 * that actually threw in production: the conditional `useAppStore` subscription
 * that reshuffled this component's hooks the moment `currentProject` hydrated,
 * and the structured plan view's `attributes ?? {}` guard, which only rescued the
 * nullish case. Both are pinned here against the destroyed / COMPLETED session
 * shape as well as the HUMAN_REVIEW one.
 */
import React, { Component } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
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
import { useAppStore } from '../store/useAppStore';
import { DiffPanel } from '../pipeline/DiffPanel';
import { CostEstimationPanel } from '../pipeline/CostEstimationPanel';
import TimelineTabPanel from '../pipeline/TimelineTabPanel';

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

/** Socket double that records constructions so frames can be replayed on demand. */
let sockets: FrameSocket[] = [];

class FrameSocket {
  static OPEN = 1;
  readyState = 1;
  readonly url: string;
  onmessage?: (event: { data: string }) => void;
  closed = 0;
  constructor(url: string) {
    this.url = url;
    sockets.push(this);
  }
  send(): void {}
  close(code = 1000): void {
    this.closed = code;
    this.readyState = 3;
  }
  /** Deliver a raw frame exactly as the wire would. */
  emit(frame: unknown): void {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
}

/** Sentinel boundary: turns "the view exploded" into an assertion, not a crash. */
class CrashBoundary extends Component<{ children: React.ReactNode }, { message: string | null }> {
  state = { message: null as string | null };
  static getDerivedStateFromError(error: Error) {
    return { message: error?.message ?? String(error) };
  }
  render() {
    if (this.state.message) {
      return <div data-testid="crash-boundary">{this.state.message}</div>;
    }
    return this.props.children;
  }
}

const crashed = (): string | null => screen.queryByTestId('crash-boundary')?.textContent ?? null;

const flushMicrotasks = async (): Promise<void> => {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
};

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
    <CrashBoundary>
      <MemoryRouter initialEntries={[`/pipelines/${SID}/generate?tab=${tab}`]}>
        <Routes>
          <Route path="/pipelines/:id/generate" element={<PipelineDetailView />} />
        </Routes>
      </MemoryRouter>
    </CrashBoundary>,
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
  sockets = [];
  (globalThis as unknown as { WebSocket: unknown }).WebSocket = FrameSocket;
  // The stream hook refuses to dial without a bearer token — supply a dummy one so
  // the frame-handling path is actually exercised.
  localStorage.setItem('iacgenie_token', 'test-token');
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
    connectionState: 'disconnected',
  } as never);
  // The app store is GLOBAL: `currentProject` hydrates asynchronously on every
  // authenticated route, which is what flips PipelineDetailView's hook count.
  useAppStore.setState({ currentProject: null, deploymentMode: 'aws' } as never);
});

describe('PipelineDetailView — HUMAN_REVIEW session with a recorded tofu plan', () => {
  it.each(TABS)('renders ?tab=%s when the store collections hydrate as undefined', (tab) => {
    seedSparseStore();
    renderView(tab);

    // Shell + always-mounted furniture survived the sparse store.
    expect(screen.getByTestId('pipeline-detail-view')).toBeInTheDocument();
    expect(screen.getAllByText('Run orchestration options').length).toBeGreaterThan(0); // U1.3 copy sweep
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
    const { rerender } = render(<TofuPlanOutput output="" planData={{} as never} />);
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

// ===========================================================================
// ROUND 2 — the crash b39c28a MISSED, plus the destroyed / COMPLETED session
// ===========================================================================
/**
 * Field evidence after shipping b39c28a: the fresh bundle loaded, /dashboard,
 * /generator and /pipelines rendered, yet EVERY /pipelines/<id>/... route that
 * mounts PipelineDetailView still tripped the app error boundary with
 * `TypeError: Cannot read properties of undefined (reading 'length')`.
 *
 * Root cause (found by replaying the real hydration sequence in jsdom): the view
 * subscribed to `useAppStore` INSIDE a ternary —
 *
 *     const hasPermission = currentProject ? useAppStore(...) : true;
 *
 * `currentProject` is global state that lands asynchronously (project list /
 * project switch). The instant it flipped null -> project the component's hook
 * COUNT changed, so every subscription declared afterwards sat in the wrong
 * slot and React compared the previous render's dependency arrays positionally:
 * `areHookInputsEqual(prevDeps, nextDeps)` read `prevDeps.length` off
 * `undefined`. Stack: `usePipelineStore((s) => s.reconnects)` <- PipelineDetailView.
 * That is why the blast radius was "every pipeline route, every tab, every
 * session" and why it looked session-dependent (whoever loaded last won).
 *
 * Second, independent site: `TofuPlanOutput`'s structured plan view guarded
 * `resource.attributes ?? {...}` — which only rescues the NULLISH shape. Rows
 * persisted as `attributes: {}` (or half-filled) are truthy, so the first
 * `.length` read on a missing bucket threw when an operator expanded the row.
 */

/** A session that ran to completion and whose Floci namespace was torn down. */
const DESTROYED_SESSION = {
  id: SID,
  name: 'Sandbox (destroyed)',
  phase: 'complete',
  status: 'completed',
  currentPhaseProgress: 100,
  startTime: new Date('2026-03-08T09:00:00Z').toISOString(),
  elapsedSeconds: 1830,
  retryCount: 2,
  errorCount: 0,
};

/** Restored-from-archive record: the enum-ish fields simply are not there. */
const HOLLOW_SESSION = {
  id: SID,
  name: 'Archived session',
} as unknown as typeof DESTROYED_SESSION;

const DESTROYED_TABS = ['overview', 'infrastructure', 'diff', 'timeline', 'observability'] as const;

describe('ROUND 2 — destroyed / COMPLETED session', () => {
  it.each(DESTROYED_TABS)('renders ?tab=%s for a completed+destroyed session', (tab) => {
    svc.getSimStatus.mockResolvedValue({ status: 'destroyed', state: { status: 'destroyed' } });
    usePipelineStore.setState({
      activePipeline: DESTROYED_SESSION,
      phaseHistory: [
        { phase: 'plan_review', status: 'success', startedAt: '', completedAt: '', details: '' },
        { phase: 'apply', status: 'success', startedAt: '', completedAt: '', duration: 42, details: '' },
        { phase: 'complete', status: 'success', startedAt: '', completedAt: '', details: '' },
      ],
      pipelineLogs: [
        { timestamp: new Date().toISOString(), phase: 'apply', message: 'Apply complete!', level: 'info' },
        { timestamp: new Date().toISOString(), phase: 'complete', message: undefined, level: undefined },
      ],
      errorMessage: null,
    } as never);

    renderView(tab);

    expect(crashed()).toBeNull();
    expect(screen.getByTestId('pipeline-detail-view')).toBeInTheDocument();
    expect(screen.getByText('Agent Reasoning Stream')).toBeInTheDocument();
  });

  it('survives a session record whose fields are all missing (archive restore)', () => {
    usePipelineStore.setState({
      activePipeline: HOLLOW_SESSION,
      phaseHistory: undefined,
      pipelineLogs: undefined,
    } as never);

    renderView('overview');

    expect(crashed()).toBeNull();
    // Legacy (non-tofu-phase) branch is what a hollow record falls into.
    expect(screen.queryByText('No active pipeline')).not.toBeInTheDocument();
  });

  it('renders the destroyed lifecycle recap without a bound plan document', async () => {
    svc.getSimStatus.mockResolvedValue({
      status: 'destroyed',
      state: { status: 'destroyed', verify: { items: [] }, artifacts: [] },
    });
    usePipelineStore.setState({ activePipeline: DESTROYED_SESSION } as never);

    renderView('overview');
    await flushMicrotasks();

    expect(crashed()).toBeNull();
    // SimulatedApplySection is lazy-loaded (React.lazy) — wait for Suspense resolve.
    await waitFor(() => expect(screen.getByTestId('sim-section')).toBeInTheDocument());
  });
});

describe('ROUND 2 — crash site #1: hook order must not depend on global state', () => {
  it('hydrating currentProject after mount does not reshuffle hooks', async () => {
    seedSparseStore();
    renderView('overview');
    await flushMicrotasks();
    expect(crashed()).toBeNull();

    // Exactly what the app does when the project list lands (or the operator
    // switches projects from the dropdown).
    act(() => {
      useAppStore.setState({ currentProject: { id: 'proj-7', name: 'payments' } } as never);
    });
    await flushMicrotasks();
    expect(crashed()).toBeNull();

    act(() => {
      useAppStore.setState({ currentProject: { id: 'proj-8', name: 'checkout' } } as never);
    });
    await flushMicrotasks();
    expect(crashed()).toBeNull();

    // ...and clearing it again (logout / project deletion).
    act(() => {
      useAppStore.setState({ currentProject: null } as never);
    });
    await flushMicrotasks();
    expect(crashed()).toBeNull();

    expect(screen.getByTestId('pipeline-detail-view')).toBeInTheDocument();
  });

  it('grants edit rights from the hydrated project without a second subscription', () => {
    seedSparseStore();
    useAppStore.setState({
      currentProject: { id: 'proj-7', name: 'payments' },
      user: { roles: { projects: { 'proj-7': 'owner' } } },
    } as never);

    renderView('overview');

    expect(crashed()).toBeNull();
    expect(useAppStore.getState().hasProjectEditAccess('proj-7')).toBe(true);
  });

  it('the manual reconnect affordance never invokes a hook from a click handler', async () => {
    seedSparseStore();
    renderView('overview');

    // The mount effect arms `connecting`; force the failure state the affordance
    // waits for before clicking it.
    act(() => {
      usePipelineStore.setState({ connectionState: 'error', errorMessage: 'socket dropped' } as never);
    });

    const button = screen.getByLabelText('Reconnect to event stream');
    fireEvent.click(button);
    await flushMicrotasks();

    expect(crashed()).toBeNull();
  });
});

describe('ROUND 2 — crash site #2: recorded plan documents with partial rows', () => {
  const expandRow = (address: string) => {
    const row = screen
      .getAllByRole('button')
      .find((element) => (element.textContent || '').includes(address) && element.getAttribute('aria-expanded') !== null);
    expect(row).toBeDefined();
    fireEvent.click(row!);
  };

  it('expanding a row whose attributes bucket is an EMPTY object does not throw', () => {
    render(
      <CrashBoundary>
        <TofuPlanOutput
          output=""
          planData={
            {
              resources: [{ address: 'aws_vpc.main', category: 'add', actions: ['add'], attributes: {} }],
            } as never
          }
        />
      </CrashBoundary>,
    );
    expandRow('aws_vpc.main');
    expect(crashed()).toBeNull();
    expect(screen.getByText(/No attribute-level differences reported/)).toBeInTheDocument();
  });

  it('expanding a HALF-FILLED attribute diff, non-array actions, junk summary', () => {
    render(
      <CrashBoundary>
        <TofuPlanOutput
          output=""
          planData={
            {
              resource_summary: { add: 'three' },
              resources: [
                {
                  address: 'aws_subnet.public',
                  category: 'add',
                  actions: 'add',
                  attributes: { added: ['cidr_block'], updated: [{ attribute: 'tags' }] },
                },
                { address: '', category: 'weird', actions: null, attributes: null },
              ],
            } as never
          }
        />
      </CrashBoundary>,
    );
    expandRow('aws_subnet.public');
    expect(crashed()).toBeNull();
    expect(screen.getByText('+ cidr_block')).toBeInTheDocument();

    // Junk category collapses into the "Other" bucket instead of exploding.
    expandRow('aws_subnet.public');
    expect(crashed()).toBeNull();
  });

  it('renders a plan document that is empty, null-bodied or resource-less', () => {
    const { rerender } = render(
      <CrashBoundary>
        <TofuPlanOutput output="" planData={{} as never} />
      </CrashBoundary>,
    );
    expect(crashed()).toBeNull();

    rerender(
      <CrashBoundary>
        <TofuPlanOutput output="" planData={{ resources: null, resource_summary: null } as never} />
      </CrashBoundary>,
    );
    expect(crashed()).toBeNull();

    rerender(
      <CrashBoundary>
        <TofuPlanOutput output="" planData={{ resources: [null, undefined, 42] } as never} />
      </CrashBoundary>,
    );
    expect(crashed()).toBeNull();
  });
});

describe('ROUND 2 — frame handling + reducer tolerance', () => {
  it('terse frames without a data payload degrade instead of exploding', async () => {
    seedSparseStore();
    renderView('overview');
    await flushMicrotasks();
    expect(sockets.length).toBeGreaterThan(0);

    const socket = sockets[sockets.length - 1];
    act(() => {
      socket.emit({ type: 'log_entry' });
      socket.emit({ type: 'phase_transition' });
      socket.emit({ type: 'session_complete' });
      socket.emit({ type: 'clarify_question' });
      socket.emit({ type: 'session_complete', data: { status: 'success', files: null } });
    });
    await flushMicrotasks();

    expect(crashed()).toBeNull();
    // The bodiless `log_entry` frame is now PROCESSED (defaults applied) rather
    // than swallowed by the socket's parse guard.
    const logs = usePipelineStore.getState().pipelineLogs ?? [];
    expect(logs.some((entry) => entry.phase === 'complete')).toBe(true);
  });

  it('clarify/spec reducers tolerate undefined conversation containers', () => {
    usePipelineStore.setState({
      clarifyConversations: undefined,
      specDrafts: undefined,
    } as never);

    expect(() => {
      const store = usePipelineStore.getState();
      store.setClarifyConversation('sid-1', undefined as never);
      store.addClarifyMessage('sid-1', {
        id: 'm1',
        role: 'agent',
        content: 'need a CIDR?',
        timestamp: new Date().toISOString(),
      });
      store.addSpecDraft('sid-1', 'vpc with /16');
    }).not.toThrow();

    const state = usePipelineStore.getState();
    expect(state.clarifyConversations?.['sid-1']).toHaveLength(1);
    expect(state.specDrafts?.['sid-1']).toEqual(['vpc with /16']);
  });
});

describe('ROUND 2 — neighbouring leaves stay inert on hostile inputs', () => {
  it('DiffPanel / CostEstimationPanel / TimelineTabPanel survive undefined inputs', () => {
    render(
      <CrashBoundary>
        <>
          <DiffPanel resources={undefined as never} />
          <CostEstimationPanel metrics={{ metrics: undefined } as never} resources={undefined} compact />
          <TimelineTabPanel stateHistory={undefined as never} />
          <TimelineTabPanel stateHistory={[]} />
        </>
      </CrashBoundary>,
    );

    expect(crashed()).toBeNull();
  });
});
