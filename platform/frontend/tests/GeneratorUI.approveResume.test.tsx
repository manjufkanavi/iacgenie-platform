// SPDX-License-Identifier: MPL-2.0
/**
 * BUG 6 — approve reliability at the UI layer: optimistic exit from the
 * review screen (latch), no duplicate dispatch, honest reconciliation of
 * failed/completed jobs via REST polling when WS frames never arrive.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider } from '../types';

const PROJECT_ID = 'proj-approve-resume';
const SESSION_ID = 'wf-approve-resume-1';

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

const mountAtReview = async () => {
  const view = render(<GeneratorUI />);
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Submit prompt' })); });
  await waitFor(() => expect(screen.getByTestId('inline-review-panel')).toBeInTheDocument());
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
  wsHarness.reset();
  useProjectStore.setState({ currentProjectId: PROJECT_ID });
  useAppStore.setState({
    generatorConfig: { model: 'ollama-llama3', provider: CloudProvider.AWS },
    modelConfigs: [], lastGenerationMetadata: null,
    currentProject: { id: PROJECT_ID, name: 'P', description: '', cm_tool: 'none' },
  });
});

afterEach(() => { vi.unstubAllGlobals(); });

describe('GeneratorUI — approve resume reliability (BUG 6)', () => {
  it('successful approve leaves the review screen optimistically; button can never re-fire', async () => {
    await mountAtReview();
    await act(async () => { fireEvent.click(screen.getByTestId('inline-review-panel')); });

    await waitFor(() => expect(svcMocks.approvePhase).toHaveBeenCalledWith(SESSION_ID));
    // Optimistic exit: review stub gone, generating checklist owns the screen.
    await waitFor(() => expect(screen.queryByTestId('inline-review-panel')).not.toBeInTheDocument());
    expect(screen.getByText('Generating Infrastructure Code')).toBeInTheDocument();
    // No duplicate dispatch even after extra renders/ticks.
    await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
    expect(svcMocks.approvePhase).toHaveBeenCalledTimes(1);
  });

  it('failed approve POST keeps the gate (retry possible, no latch)', async () => {
    svcMocks.approvePhase.mockResolvedValue({
      success: false,
      error: { code: 'CM_TOOL_REQUIRED', message: 'elect a CM tool first', statusCode: 409 },
    });
    await mountAtReview();
    await act(async () => { fireEvent.click(screen.getByTestId('inline-review-panel')); });

    await waitFor(() => expect(screen.getByTestId('inline-review-panel')).toBeInTheDocument());
    // No optimistic exit on failure — the gate stays for a user-driven retry.
    expect(screen.queryByText('Generating Infrastructure Code')).not.toBeInTheDocument();
    // Retry allowed: click again -> second POST happens (user-driven retry).
    await act(async () => { fireEvent.click(screen.getByTestId('inline-review-panel')); });
    await waitFor(() => expect(svcMocks.approvePhase).toHaveBeenCalledTimes(2));
  });

  it('reconciliation surfaces a failed job honestly (WS frames lost)', async () => {
    geminiMocks.pollGenerationStatus.mockResolvedValue({
      job_id: SESSION_ID,
      status: 'failed',
      logs: [{ stage: 'generate', status: 'error', message: 'worker exploded', timestamp: new Date().toISOString() }],
      code: [],
    });
    await mountAtReview();
    await act(async () => { fireEvent.click(screen.getByTestId('inline-review-panel')); });

    await waitFor(() => expect(screen.getByText('Generation Failed')).toBeInTheDocument(), { timeout: 3_000 });
    expect(screen.getByText('worker exploded')).toBeInTheDocument();
  });

  it('reconciliation completes the job via REST when session_complete never arrives', async () => {
    geminiMocks.pollGenerationStatus.mockResolvedValue({ job_id: SESSION_ID, status: 'completed', logs: [], code: [] });
    svcMocks.getSessionCode.mockResolvedValue({
      success: true,
      data: { code: [{ name: 'main.tf', content: 'resource "null_resource" "x" {}', language: 'hcl' }] },
    });
    await mountAtReview();
    await act(async () => { fireEvent.click(screen.getByTestId('inline-review-panel')); });

    await waitFor(() => expect(screen.getByText('Generation Complete')).toBeInTheDocument(), { timeout: 3_000 });
    expect(svcMocks.approvePhase).toHaveBeenCalledTimes(1);
  });
});
