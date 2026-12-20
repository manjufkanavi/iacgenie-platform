// SPDX-License-Identifier: MPL-2.0
/**
 * Cards 5/6 — gate-aware review rendering (approve\u2192spec-loop fix):
 *   * HUMAN_REVIEW + pending_human_gate='plan_approval' renders the PLAN view
 *     and NOT the spec panel's "Approve & Continue";
 *   * absent/null gate renders the LEGACY spec panel (old sessions untouched);
 *   * "Approve Plan & Continue" fires POST plan/approve FIRST, then
 *     human-review/approve with action:"approve" (SD1 two-step resume);
 *   * gate='other' shows the raw escalation reason + retry (no spec panel).
 * R2 (gate-refetch race): the WS transition frame precedes the worker
 * finalizer's pending_human_gate stamp commit; a one-shot poll inside that
 * ~50ms window reads gate=null and sticks the legacy spec panel. The bounded
 * HUMAN_REVIEW refetch must recover WITHOUT any remount/reload.
 * Mocking scaffolding copied verbatim from GeneratorUI.planGate.test.tsx.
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

describe('GeneratorUI — gate-refetch race (R2 finalize-stamp window)', () => {
  it('refetches the gate while parked at HUMAN_REVIEW (finalize-stamp race)', async () => {
    // First poll lands BEFORE the finalizer commits the stamp (gate absent);
    // every subsequent poll returns the committed gate.
    geminiMocks.pollGenerationStatus
      .mockReset()
      .mockResolvedValueOnce({ job_id: SESSION_ID, status: 'HUMAN_REVIEW', logs: [], code: [] })
      .mockResolvedValue({
        job_id: SESSION_ID, status: 'HUMAN_REVIEW', logs: [], code: [],
        pending_human_gate: 'plan_approval',
        escalation_reason: 'apply blocked by plan gate: Plan approval required',
      });

    vi.useFakeTimers();
    try {
      render(<GeneratorUI />);
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Submit prompt' }));
      });
      // Settle the one-shot fetchQuestions call (deps flip to HUMAN_REVIEW).
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      // The race window: gate read as null -> legacy spec panel is up.
      expect(screen.queryByTestId('plan-approval-panel')).not.toBeInTheDocument();

      // The bounded refetch re-polls while parked; the committed gate now wins.
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(screen.getByTestId('plan-approval-panel')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Approve Plan & Continue' })).toBeInTheDocument();
      // No remount/reload happened, and the refetch really re-polled beyond
      // the initial one-shot fetch.
      expect(geminiMocks.pollGenerationStatus.mock.calls.length).toBeGreaterThan(1);
    } finally {
      vi.useRealTimers();
    }
  });
});
