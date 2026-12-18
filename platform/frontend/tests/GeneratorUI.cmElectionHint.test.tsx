// SPDX-License-Identifier: MPL-2.0
/**
 * P5.1 — GeneratorUI × CM-tool election hint + approve honesty backstop.
 *
 * Clones the wsHarness pattern from tests/GeneratorUI.designReview.test.tsx:
 *   1. composite spec + project cm_tool='none'  -> hint visible; electing a tool
 *      saves the project default (existing PUT verb) and auto-retries approve;
 *   2. flat/legacy spec                        -> NO hint, review panel unchanged
 *      (legacy zero-diff pin);
 *   3. composite spec + project already elected -> NO hint;
 *   4. approve resolves {success:false} (apiClient never throws on HTTP errors)
 *      -> honest error toast, never the false "Generation approved" success.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider, type GeneratedFile } from '../types';

const PROJECT_ID = 'proj-cm-election-1';
const LOCAL_MODEL = 'ollama-llama3';
const SESSION_ID = 'wf-cm-session-1';

const COMPOSITE_SPEC_JSON = JSON.stringify({
  components: [
    { id: 'infra', tool: 'opentofu', resources: ['aws_instance.web'] },
    { id: 'web-cm', tool: 'ansible' },
  ],
});
const FLAT_SPEC_JSON = JSON.stringify({ provider: 'aws', resources: ['aws_instance.web'] });

/** Mutable websocket snapshot, re-read on every hook invocation. */
const wsHarness = vi.hoisted(() => {
  const snapshot = {
    status: 'pending',
    rawStatus: '',
    logs: [] as unknown[],
    connected: true,
    clarifyQuestions: null as string[] | null,
    clarifyOptions: undefined as unknown,
    setClarifyQuestions: vi.fn(),
    refinedSpec: '' as string,
    generatedCode: null as GeneratedFile[] | null,
    diagramState: null as unknown,
  };
  return {
    snapshot,
    reset: () => {
      snapshot.status = 'pending';
      snapshot.rawStatus = '';
      snapshot.logs = [];
      snapshot.connected = true;
      snapshot.clarifyQuestions = null;
      snapshot.clarifyOptions = undefined;
      snapshot.refinedSpec = '';
      snapshot.generatedCode = null;
      snapshot.diagramState = null;
    },
  };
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

const projectMocks = vi.hoisted(() => ({ updateProject: vi.fn() }));

const toastMocks = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));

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
      status: snap.status,
      pipelineState: 'IDLE',
      rawStatus: snap.rawStatus,
      logs: snap.logs,
      setLogs: vi.fn(),
      connected: snap.connected,
      isHumanReview: false,
      humanReviewReason: null,
      clarifyQuestions: snap.clarifyQuestions,
      setClarifyQuestions: snap.setClarifyQuestions,
      clarifyOptions: snap.clarifyOptions,
      setClarifyOptions: vi.fn(),
      refinedSpec: snap.refinedSpec,
      setRefinedSpec: vi.fn(),
      subscribe: vi.fn(),
      unsubscribe: vi.fn(),
      generatedCode: snap.generatedCode,
      diagramState: snap.diagramState,
      error: null,
    };
  },
}));

// Everything else on workflowService stays REAL; only these five are doubled.
vi.mock('../services/workflowService', async () => {
  const actual = await vi.importActual<typeof import('../services/workflowService')>(
    '../services/workflowService'
  );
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

vi.mock('../services/projectService', () => ({
  __esModule: true,
  projectService: { updateProject: (...args: unknown[]) => projectMocks.updateProject(...args) },
}));

vi.mock('../ui/MonacoWorkspacePanel', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => createElement('div', { 'data-testid': 'workspace-panel-stub' }),
  };
});

vi.mock('../pipeline/InlineReviewPanel', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: (props: { onApprove: () => void; onAbort: () => void; refinedSpec: unknown }) =>
      createElement(
        'button',
        { onClick: props.onApprove, 'data-testid': 'inline-review-panel' },
        'Approve & Continue'
      ),
  };
});

vi.mock('../pipeline/PromptCanvas', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: ({ onSubmit }: { onSubmit: () => void }) =>
      createElement('button', { type: 'button', onClick: onSubmit }, 'Submit prompt'),
  };
});

vi.mock('../ui/AiChatPromptBar', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => createElement('div', { 'data-testid': 'prompt-bar' }),
  };
});

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: Object.assign(vi.fn(), { success: toastMocks.success, error: toastMocks.error }),
}));

/** Shaped like a real Keycloak access token (ApiClient only forwards JWT-looking ones). */
const REALISTIC_KEYCLOAK_JWT = `eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.${'payload'.repeat(12)}.sig-${'signature'.repeat(8)}`;

const jsonResponse = (body: unknown, ok = true) => ({
  ok,
  status: ok ? 200 : 500,
  json: async () => body,
  text: async () => JSON.stringify(body),
});

/** Mount + kick off a generation so `jobId` becomes non-null. */
const mountAndStart = async () => {
  const view = render(<GeneratorUI />);
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Submit prompt' }));
  });
  return view.rerender;
};

describe('GeneratorUI — CM tool election hint (P5.1)', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', REALISTIC_KEYCLOAK_JWT);

    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({})));

    geminiMocks.startGeneration.mockReset().mockResolvedValue({
      job_id: SESSION_ID,
      session_id: SESSION_ID,
    });
    geminiMocks.pollGenerationStatus
      .mockReset()
      .mockResolvedValue({ status: 'running', logs: [], code: [] });
    geminiMocks.downloadProject.mockReset().mockResolvedValue(undefined);
    geminiMocks.submitClarifyAnswer.mockReset().mockResolvedValue(undefined);

    svcMocks.getSessionCode
      .mockReset()
      .mockResolvedValue({ success: true, data: { session_id: SESSION_ID, code: [] } });
    svcMocks.approvePhase.mockReset().mockResolvedValue({ success: true });
    svcMocks.abortSession.mockReset().mockResolvedValue({ success: true });
    svcMocks.getDiagram
      .mockReset()
      .mockResolvedValue({
        success: true,
        data: { status: 'pending', artifact_key: null, error: null },
      });
    svcMocks.reexportDiagram.mockReset().mockResolvedValue({ success: true });

    projectMocks.updateProject
      .mockReset()
      .mockResolvedValue({ id: PROJECT_ID, name: 'Atlas', description: '', cm_tool: 'ansible' });

    toastMocks.success.mockReset();
    toastMocks.error.mockReset();

    wsHarness.reset();
    wsHarness.snapshot.rawStatus = 'HUMAN_REVIEW';
    wsHarness.snapshot.status = 'paused';

    useProjectStore.setState({ currentProjectId: PROJECT_ID });
    useAppStore.setState({
      generatorConfig: { model: LOCAL_MODEL, provider: CloudProvider.AWS },
      modelConfigs: [],
      lastGenerationMetadata: null,
      currentProject: { id: PROJECT_ID, name: 'Atlas', description: '', cm_tool: 'none' },
      hasProjectEditAccess: () => true,
      navigate: vi.fn(),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('composite spec + project default none -> hint appears; electing saves the default and retries approve', async () => {
    wsHarness.snapshot.refinedSpec = COMPOSITE_SPEC_JSON;
    await mountAndStart();

    // Proactive hint at the review gate.
    expect(screen.getByTestId('cm-election-hint')).toBeInTheDocument();
    expect(screen.getByText(/This request also needs configuration management/i)).toBeInTheDocument();
    expect(screen.getByTestId('cm-election-hint-declared-badge')).toHaveTextContent('ansible');

    // Elect Ansible: existing PUT verb + auto-retry of the gated approve.
    await act(async () => {
      fireEvent.click(screen.getByTestId('cm-election-hint-tool-ansible'));
    });

    await waitFor(() =>
      expect(projectMocks.updateProject).toHaveBeenCalledWith(
        PROJECT_ID,
        expect.objectContaining({ cm_tool: 'ansible' })
      )
    );
    await waitFor(() => expect(svcMocks.approvePhase).toHaveBeenCalledWith(SESSION_ID));
    // Hint disappears once the store row carries the elected tool.
    await waitFor(() =>
      expect(screen.queryByTestId('cm-election-hint')).not.toBeInTheDocument()
    );
  });

  it('flat/legacy spec -> NO hint and the review panel renders unchanged (legacy zero-diff)', async () => {
    wsHarness.snapshot.refinedSpec = FLAT_SPEC_JSON;
    await mountAndStart();

    expect(screen.queryByTestId('cm-election-hint')).not.toBeInTheDocument();
    // The review panel itself is untouched by the feature.
    expect(screen.getByTestId('inline-review-panel')).toBeInTheDocument();
  });

  it('composite spec + project already elected -> NO hint', async () => {
    wsHarness.snapshot.refinedSpec = COMPOSITE_SPEC_JSON;
    useAppStore.setState({
      currentProject: { id: PROJECT_ID, name: 'Atlas', description: '', cm_tool: 'ansible' },
    });
    await mountAndStart();

    expect(screen.queryByTestId('cm-election-hint')).not.toBeInTheDocument();
    expect(screen.getByTestId('inline-review-panel')).toBeInTheDocument();
  });

  it('approve resolving {success:false} -> honest error toast, never the false success (backstop)', async () => {
    wsHarness.snapshot.refinedSpec = FLAT_SPEC_JSON;
    svcMocks.approvePhase.mockResolvedValue({
      success: false,
      error: {
        code: 'CM_TOOL_REQUIRED',
        message: 'CM_TOOL_REQUIRED: spec declares ansible but project cm_tool is none',
        statusCode: 409,
      },
    });
    await mountAndStart();

    await act(async () => {
      fireEvent.click(screen.getByTestId('inline-review-panel'));
    });

    await waitFor(() =>
      expect(toastMocks.error).toHaveBeenCalledWith(expect.stringContaining('CM_TOOL_REQUIRED'))
    );
    expect(toastMocks.success).not.toHaveBeenCalledWith('Generation approved. Resuming pipeline...');
    // Failure path must NOT reset into the generating state.
    expect(screen.getByTestId('inline-review-panel')).toBeInTheDocument();
  });
});
