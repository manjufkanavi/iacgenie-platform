// SPDX-License-Identifier: MPL-2.0
/**
 * T6 — GeneratorUI × merged review card wiring (prop-capture strategy).
 *
 * The standalone DesignReviewPanel render was folded INTO InlineReviewPanel,
 * which this suite mocks — so panel TEXT assertions are vacuous here (they
 * live in the untouched tests/DesignReviewPanel.test.tsx). Instead we assert
 * WIRING by capturing the props passed to the mocked InlineReviewPanel:
 *   (a) review gate hidden before HUMAN_REVIEW;
 *   (b)+(d) diagram prop flows pending → ready after the refetch (prop capture);
 *   (c) InlineReviewPanel still renders with a working Approve even when the
 *       diagram errors (regression pin);
 *   (d) the poll fires on the HUMAN_REVIEW transition (getDiagram called).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider, type GeneratedFile } from '../types';

const PROJECT_ID = 'proj-diag-1';
const LOCAL_MODEL = 'ollama-llama3';
const SESSION_ID = 'wf-diag-session-1';
const DIAGRAM_XML = '<mxGraphModel><root><mxCell id="vpc"/></root></mxGraphModel>';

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
    refinedSpec: 'Refined spec: EKS + DynamoDB',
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
      snapshot.refinedSpec = 'Refined spec: EKS + DynamoDB';
      snapshot.generatedCode = null;
      snapshot.diagramState = null;
    },
  };
});

/** Panel prop capture (Monaco workspace + inline review gate). */
const captures = vi.hoisted(() => ({
  panel: undefined as { files: GeneratedFile[] } | undefined,
  reviewVisible: false,
  reviewProps: undefined as undefined | { diagram?: any; sessionId?: string; onReexported?: () => void },
  approve: undefined as undefined | (() => void),
  reset: () => {
    captures.panel = undefined;
    captures.reviewVisible = false;
    captures.reviewProps = undefined;
    captures.approve = undefined;
  },
}));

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

vi.mock('../ui/MonacoWorkspacePanel', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: (props: { files: GeneratedFile[] }) => {
      captures.panel = props;
      return createElement('div', { 'data-testid': 'workspace-panel-stub' });
    },
  };
});

vi.mock('../pipeline/InlineReviewPanel', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: (props: any) => {
      captures.reviewVisible = true;
      captures.reviewProps = props;
      captures.approve = props.onApprove;
      return createElement(
        'button',
        { onClick: props.onApprove, 'data-testid': 'inline-review-panel' },
        'Approve & Continue'
      );
    },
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
  default: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn() }),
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

describe('GeneratorUI — DesignReviewPanel wiring (T4)', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', REALISTIC_KEYCLOAK_JWT);

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => jsonResponse({}))
    );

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

    wsHarness.reset();
    captures.reset();

    useProjectStore.setState({ currentProjectId: PROJECT_ID });
    useAppStore.setState({
      generatorConfig: { model: LOCAL_MODEL, provider: CloudProvider.AWS },
      modelConfigs: [],
      lastGenerationMetadata: null,
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('(a) panel stays hidden before HUMAN_REVIEW', async () => {
    await mountAndStart();

    expect(captures.reviewVisible).toBe(false);
    expect(svcMocks.getDiagram).not.toHaveBeenCalled();
  });

  it('(b)+(d) review panel receives the pending diagram prop and flips to ready after the refetch (prop capture)', async () => {
    wsHarness.snapshot.rawStatus = 'HUMAN_REVIEW';
    wsHarness.snapshot.status = 'paused';

    const rerender = await mountAndStart();

    // (d) The transition fired the poll fallback exactly once (t=0s rung).
    expect(svcMocks.getDiagram).toHaveBeenCalledWith(SESSION_ID);

    // Pending state — diagram prop captured on the mocked review panel.
    expect(captures.reviewProps?.sessionId).toBe(SESSION_ID);
    expect(captures.reviewProps?.diagram?.status).toBe('pending');

    // A diagram_ready WS frame triggers an immediate refetch; serve `ready`.
    svcMocks.getDiagram.mockResolvedValue({
      success: true,
      data: {
        status: 'ready',
        artifact_key: `artifacts/diagrams/${SESSION_ID}/design.drawio`,
        xml: DIAGRAM_XML,
      },
    });
    wsHarness.snapshot.diagramState = { status: 'ready', artifactKey: null, error: null };
    await act(async () => {
      rerender(<GeneratorUI />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(svcMocks.getDiagram).toHaveBeenCalledTimes(2);
    expect(captures.reviewProps?.diagram?.status).toBe('ready');
    expect(captures.reviewProps?.diagram?.xml).toBe(DIAGRAM_XML);
  });

  it('(c) InlineReviewPanel still renders and Approve remains wired (regression pin)', async () => {
    wsHarness.snapshot.rawStatus = 'HUMAN_REVIEW';
    wsHarness.snapshot.status = 'paused';
    // Diagram error must NOT block the review gate.
    svcMocks.getDiagram.mockResolvedValue({
      success: true,
      data: { status: 'error', artifact_key: null, error: 'sidecar unreachable' },
    });

    await mountAndStart();

    expect(screen.getByTestId('inline-review-panel')).toBeInTheDocument();
    expect(captures.reviewVisible).toBe(true);
    expect(captures.reviewProps?.diagram?.status).toBe('error');

    await act(async () => {
      fireEvent.click(screen.getByTestId('inline-review-panel'));
    });
    expect(svcMocks.approvePhase).toHaveBeenCalled();
  });
});
