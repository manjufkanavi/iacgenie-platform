// SPDX-License-Identifier: MPL-2.0
/**
 * Cards 5/6 — gate-aware review rendering (approve\u2192spec-loop fix):
 *   * HUMAN_REVIEW + pending_human_gate='plan_approval' renders the PLAN view
 *     and NOT the spec panel's "Approve & Continue";
 *   * absent/null gate renders the LEGACY spec panel (old sessions untouched);
 *   * "Approve Plan & Continue" fires POST plan/approve FIRST, then
 *     human-review/approve with action:"approve" (SD1 two-step resume);
 *   * gate='other' shows the raw escalation reason + retry (no spec panel).
 * Mocking scaffolding copied verbatim from GeneratorUI.approveResume.test.tsx.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider } from '../types';

const PROJECT_ID = 'proj-plan-gate';
const SESSION_ID = 'wf-plan-gate-1';

const wsHarness = vi.hoisted(() => {
  const snapshot = {
    status: 'paused',
    rawStatus: 'HUMAN_REVIEW' as string,
    logs: [] as unknown[],
    connected: true,
    clarifyQuestions: null as string[] | null,
    clarifyOptions: undefined as unknown,
    setClarifyQuestions: vi.fn(),
    refinedSpec: 'Refined spec: EKS + DynamoDB',
    generatedCode: null,
    diagramState: null as unknown,
  };
  return { snapshot, reset: () => {
    snapshot.status = 'paused';
    snapshot.rawStatus = 'HUMAN_REVIEW';
    snapshot.logs = [];
    snapshot.connected = true;
    snapshot.clarifyQuestions = null;
    snapshot.clarifyOptions = undefined;
    snapshot.refinedSpec = 'Refined spec: EKS + DynamoDB';
    snapshot.generatedCode = null;
    snapshot.diagramState = null;
  } };
});

const svcMocks = vi.hoisted(() => ({
  getSessionCode: vi.fn(),
  approvePhase: vi.fn(),
  abortSession: vi.fn(),
  getDiagram: vi.fn(),
  reexportDiagram: vi.fn(),
}));

const geminiMocks = vi.hoisted(() => ({
  startGeneration: vi.fn(),
  pollGenerationStatus: vi.fn(),
  downloadProject: vi.fn(),
  submitClarifyAnswer: vi.fn(),
}));

const planMocks = vi.hoisted(() => ({
  getTofuPlan: vi.fn(),
  approveTofuPlan: vi.fn(),
  revokeTofuPlan: vi.fn(),
}));

vi.mock('../services/geminiService', () => ({
  __esModule: true,
  startGeneration: geminiMocks.startGeneration,
  pollGenerationStatus: geminiMocks.pollGenerationStatus,
  downloadProject: geminiMocks.downloadProject,
  submitClarifyAnswer: geminiMocks.submitClarifyAnswer,
}));

vi.mock('../hooks/usePipelineWebSocket', () => ({
  __esModule: true,
  usePipelineWebSocket: () => {
    const snap = wsHarness.snapshot;
    return {
      status: snap.status, pipelineState: 'IDLE', rawStatus: snap.rawStatus,
      logs: snap.logs, setLogs: vi.fn(), connected: snap.connected,
      isHumanReview: false, humanReviewReason: null,
      clarifyQuestions: snap.clarifyQuestions, setClarifyQuestions: snap.setClarifyQuestions,
      clarifyOptions: snap.clarifyOptions, setClarifyOptions: vi.fn(),
      refinedSpec: snap.refinedSpec, setRefinedSpec: vi.fn(),
      subscribe: vi.fn(), unsubscribe: vi.fn(),
      generatedCode: snap.generatedCode, diagramState: snap.diagramState, error: null,
    };
  },
}));

vi.mock('../services/workflowService', async () => {
  const actual = await vi.importActual<typeof import('../services/workflowService')>('../services/workflowService');
  return {
    ...actual,
    workflowService: {
      ...actual.workflowService,
      getSessionCode: svcMocks.getSessionCode,
      approvePhase: svcMocks.approvePhase,
      abortSession: svcMocks.abortSession,
      getDiagram: svcMocks.getDiagram,
      reexportDiagram: svcMocks.reexportDiagram,
    },
  };
});

vi.mock('../services/tofuPlanService', () => {
  class TofuPlanError extends Error {
    status: number;
    constructor(message: string, status = 0) {
      super(message);
      this.status = status;
    }
  }
  const svc = {
    getTofuPlan: planMocks.getTofuPlan,
    approveTofuPlan: planMocks.approveTofuPlan,
    revokeTofuPlan: planMocks.revokeTofuPlan,
  };
  return {
    __esModule: true,
    getTofuPlan: planMocks.getTofuPlan,
    approveTofuPlan: planMocks.approveTofuPlan,
    revokeTofuPlan: planMocks.revokeTofuPlan,
    TofuPlanError,
    default: svc,
  };
});

vi.mock('../ui/MonacoWorkspacePanel', async () => {
  const { createElement } = await import('react');
  return { __esModule: true, default: () => createElement('div', { 'data-testid': 'workspace-panel-stub' }) };
});
vi.mock('../pipeline/PromptCanvas', async () => {
  const { createElement } = await import('react');
  return { __esModule: true, default: ({ onSubmit }: { onSubmit: () => void }) =>
    createElement('button', { type: 'button', onClick: onSubmit }, 'Submit prompt') };
});
vi.mock('../pipeline/InlineReviewPanel', async () => {
  const { createElement } = await import('react');
  return { __esModule: true, default: (props: { onApprove: () => void }) =>
    createElement('button', { onClick: props.onApprove, 'data-testid': 'inline-review-panel' }, 'Approve & Continue') };
});
vi.mock('../ui/AiChatPromptBar', async () => {
  const { createElement } = await import('react');
  return { __esModule: true, default: () => createElement('div', { 'data-testid': 'prompt-bar' }) };
});
vi.mock('react-hot-toast', () => ({
  default: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn() }),
}));

const jsonResponse = (body: unknown, ok = true) => ({
  ok, status: ok ? 200 : 500,
  json: async () => body, text: async () => JSON.stringify(body),
});

const PLAN_RESPONSE = {
  session_id: SESSION_ID,
  plan: null,
  resource_summary: { add: 3, change: 1, destroy: 0, no_op: 2, read: 0, total: 6 },
  plan_sha256: 'abcdef0123456789',
  approved: false,
  approval: null,
  artifacts: {},
};

const mountWithGate = async (gate: Record<string, unknown>) => {
  geminiMocks.pollGenerationStatus.mockResolvedValue({
    job_id: SESSION_ID, status: 'running', logs: [], code: [],
    ...gate,
  });
  const view = render(<GeneratorUI />);
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Submit prompt' })); });
  return view;
};

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({})));
  geminiMocks.startGeneration.mockReset().mockResolvedValue({ job_id: SESSION_ID, session_id: SESSION_ID });
  geminiMocks.pollGenerationStatus
    .mockReset()
    .mockResolvedValue({ job_id: SESSION_ID, status: 'running', logs: [], code: [] });
  geminiMocks.downloadProject.mockReset().mockResolvedValue(undefined);
  geminiMocks.submitClarifyAnswer.mockReset().mockResolvedValue(undefined);
  svcMocks.getSessionCode.mockReset().mockResolvedValue({ success: true, data: { code: [] } });
  svcMocks.approvePhase.mockReset().mockResolvedValue({ success: true });
  svcMocks.abortSession.mockReset().mockResolvedValue({ success: true });
  svcMocks.getDiagram
    .mockReset()
    .mockResolvedValue({ success: true, data: { status: 'ready', xml: '<mxGraphModel><root/></mxGraphModel>' } });
  svcMocks.reexportDiagram.mockReset().mockResolvedValue({ success: true });
  planMocks.getTofuPlan.mockReset().mockResolvedValue(PLAN_RESPONSE);
  planMocks.approveTofuPlan.mockReset().mockResolvedValue({ approved: true, plan_sha256: 'abcdef0123456789' });
  planMocks.revokeTofuPlan.mockReset().mockResolvedValue({ approved: false, revoked: false });
  wsHarness.reset();
  useProjectStore.setState({ currentProjectId: PROJECT_ID });
  useAppStore.setState({
    generatorConfig: { model: 'ollama-llama3', provider: CloudProvider.AWS },
    modelConfigs: [], lastGenerationMetadata: null,
    currentProject: { id: PROJECT_ID, name: 'P', description: '', cm_tool: 'none' },
  });
});

afterEach(() => { vi.unstubAllGlobals(); });

describe('GeneratorUI — gate-aware review rendering (plan-gate loop fix)', () => {
  it('HUMAN_REVIEW + plan_approval renders the plan view, NOT the spec panel', async () => {
    await mountWithGate({ pending_human_gate: 'plan_approval', escalation_reason: 'apply blocked by plan gate: Plan approval required' });

    await waitFor(() => expect(screen.getByTestId('plan-approval-panel')).toBeInTheDocument());
    // The SPEC panel (and its re-runs-everything button) must be GONE.
    expect(screen.queryByTestId('inline-review-panel')).not.toBeInTheDocument();
    expect(screen.queryByText('Approve & Continue')).not.toBeInTheDocument();
    // Plan summary rendered from GET /api/tofu/<sid>/plan.
    await waitFor(() => expect(planMocks.getTofuPlan).toHaveBeenCalledWith(SESSION_ID));
    expect(screen.getByText('Infrastructure Plan Approval Required')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId('plan-summary')).toBeInTheDocument());
  });

  it('null/absent gate renders the legacy spec panel unchanged', async () => {
    await mountWithGate({});
    await waitFor(() => expect(screen.getByTestId('inline-review-panel')).toBeInTheDocument());
    expect(screen.queryByTestId('plan-approval-panel')).not.toBeInTheDocument();
    expect(planMocks.getTofuPlan).not.toHaveBeenCalled();
  });

  it('"Approve Plan & Continue" fires plan/approve THEN human-review/approve (action approve)', async () => {
    await mountWithGate({ pending_human_gate: 'plan_approval' });
    await waitFor(() => expect(screen.getByTestId('plan-approval-panel')).toBeInTheDocument());

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Approve Plan & Continue' }));
    });

    await waitFor(() => expect(planMocks.approveTofuPlan).toHaveBeenCalledWith(SESSION_ID));
    await waitFor(() => expect(svcMocks.approvePhase).toHaveBeenCalledWith(SESSION_ID));
    // SD1 ORDER: the plan approval registers BEFORE the workflow resume dispatches.
    expect(planMocks.approveTofuPlan.mock.invocationCallOrder[0])
      .toBeLessThan(svcMocks.approvePhase.mock.invocationCallOrder[0]);
    // Exactly one of each \u2014 no duplicate dispatch.
    expect(planMocks.approveTofuPlan).toHaveBeenCalledTimes(1);
    expect(svcMocks.approvePhase).toHaveBeenCalledTimes(1);
    // Optimistic exit: the plan panel leaves the screen (generating owns it).
    await waitFor(() => expect(screen.queryByTestId('plan-approval-panel')).not.toBeInTheDocument());
  });

  it('failed plan/approve does NOT resume the workflow', async () => {
    planMocks.approveTofuPlan.mockRejectedValue(new Error('409 no plan to approve'));
    await mountWithGate({ pending_human_gate: 'plan_approval' });
    await waitFor(() => expect(screen.getByTestId('plan-approval-panel')).toBeInTheDocument());

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Approve Plan & Continue' }));
    });

    await waitFor(() => expect(planMocks.approveTofuPlan).toHaveBeenCalledTimes(1));
    expect(svcMocks.approvePhase).not.toHaveBeenCalled();
    // Panel stays for a user-driven retry.
    expect(screen.getByTestId('plan-approval-panel')).toBeInTheDocument();
  });

  it("gate='other' shows the escalation reason + retry, not the spec panel", async () => {
    await mountWithGate({
      pending_human_gate: 'other',
      escalation_reason: 'sim guard failed: policy missing',
    });

    await waitFor(() => expect(screen.getByTestId('escalation-panel')).toBeInTheDocument());
    expect(screen.getByTestId('escalation-reason')).toHaveTextContent('sim guard failed: policy missing');
    expect(screen.queryByTestId('inline-review-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-approval-panel')).not.toBeInTheDocument();
  });
});
