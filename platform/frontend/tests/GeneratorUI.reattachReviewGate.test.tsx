// SPDX-License-Identifier: MPL-2.0
/**
 * Acceptance test — reload during HUMAN_REVIEW must restore the review gate.
 *
 * Mount GeneratorUI (as after a page reload, jobId === null), let the
 * reload-continuity probe adopt the session parked at HUMAN_REVIEW, then
 * deliver the CURRENT PHASE via an authoritative snapshot — either the WS
 * `session_info` frame or the one-shot REST /status fallback — with NO other
 * WS events. The "Approve & Continue" button (real InlineReviewPanel) must
 * render; previously it stayed hidden until some unrelated state-changing
 * event arrived.
 *
 * The REAL usePipelineWebSocket hook runs here (no hook mock): that is the
 * surface under test. Doubles: geminiService, workflowService REST members,
 * heavyweight children, DesignReviewPanel, global WebSocket.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider } from '../types';

const PROJECT_ID = 'proj-reattach-gate';
const SESSION_ID = 'sess-reattach-review';

class MockWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static instances: MockWebSocket[] = [];
  url: string;
  readyState = 1;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onclose: ((ev: any) => void) | null = null;
  onerror: ((ev: any) => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }
  send(data: string) { this.sent.push(data); }
  close() { this.readyState = 3; }
}

const svcMocks = vi.hoisted(() => ({
  getPipelines: vi.fn(),
  getSessionStatus: vi.fn(),
  getDiagram: vi.fn(),
  getSessionLogs: vi.fn(),
  getSessionCode: vi.fn(),
  approvePhase: vi.fn(),
  abortSession: vi.fn(),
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

// Everything else on workflowService stays REAL; only the members this flow
// touches are doubled.
vi.mock('../services/workflowService', async () => {
  const actual = await vi.importActual<typeof import('../services/workflowService')>(
    '../services/workflowService'
  );
  return {
    ...actual,
    workflowService: {
      ...actual.workflowService,
      getPipelines: svcMocks.getPipelines,
      getSessionStatus: svcMocks.getSessionStatus,
      getDiagram: svcMocks.getDiagram,
      getSessionLogs: svcMocks.getSessionLogs,
      getSessionCode: svcMocks.getSessionCode,
      approvePhase: svcMocks.approvePhase,
      abortSession: svcMocks.abortSession,
      reexportDiagram: svcMocks.reexportDiagram,
    },
  };
});

vi.mock('../ui/MonacoWorkspacePanel', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => createElement('div', { 'data-testid': 'workspace-panel-stub' }),
  };
});

vi.mock('../ui/AiChatPromptBar', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => createElement('div', { 'data-testid': 'prompt-bar' }),
  };
});

vi.mock('../pipeline/PromptCanvas', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => createElement('div', { 'data-testid': 'prompt-canvas' }),
  };
});

// DesignReviewPanel is heavyweight (Monaco-backed viewer) — stub it. The
// InlineReviewPanel below stays REAL: asserting on its actual
// "Approve & Continue" button text is the whole point of this suite.
vi.mock('../pipeline/DesignReviewPanel', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => createElement('div', { 'data-testid': 'design-review-panel' }),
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

const ADOPTED_ROW = {
  id: SESSION_ID,
  build_id: '',
  status: 'HUMAN_REVIEW',
  prompt: 'p',
  user_id: 'u',
  created_at: new Date().toISOString(),
  updated_at: new Date().toISOString(),
};

describe('GeneratorUI — reattach restores the HUMAN_REVIEW gate', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', REALISTIC_KEYCLOAK_JWT);
    vi.stubGlobal('WebSocket', MockWebSocket);
    MockWebSocket.instances = [];

    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({})));

    svcMocks.getPipelines.mockReset().mockResolvedValue({
      sessions: [ADOPTED_ROW],
      total: 1,
      limit: 50,
      offset: 0,
    });
    svcMocks.getSessionStatus
      .mockReset()
      .mockResolvedValue({ success: true, data: { session_id: SESSION_ID, state: 'HUMAN_REVIEW' } });
    svcMocks.getDiagram.mockReset().mockResolvedValue({
      success: true,
      data: { status: 'ready', artifact_key: 'artifacts/k', xml: '<mxGraphModel><root/></mxGraphModel>' },
    });
    svcMocks.getSessionLogs.mockReset().mockResolvedValue({ logs: [] });
    svcMocks.getSessionCode
      .mockReset()
      .mockResolvedValue({ success: true, data: { session_id: SESSION_ID, code: [] } });
    svcMocks.approvePhase.mockReset().mockResolvedValue({ success: true });
    svcMocks.abortSession.mockReset().mockResolvedValue({ success: true });
    svcMocks.reexportDiagram.mockReset().mockResolvedValue({ success: true });

    geminiMocks.startGeneration.mockReset().mockResolvedValue({ job_id: SESSION_ID, session_id: SESSION_ID });
    geminiMocks.pollGenerationStatus
      .mockReset()
      .mockResolvedValue({ job_id: SESSION_ID, status: 'running', logs: [], code: [] });
    geminiMocks.downloadProject.mockReset().mockResolvedValue(undefined);
    geminiMocks.submitClarifyAnswer.mockReset().mockResolvedValue(undefined);

    useProjectStore.setState({ currentProjectId: PROJECT_ID });
    useAppStore.setState({
      generatorConfig: { model: 'ollama-llama3', provider: CloudProvider.AWS },
      modelConfigs: [],
      lastGenerationMetadata: null,
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  /** Render + wait for the continuity probe to adopt the session (socket dials). */
  const mountAndAdopt = async () => {
    const view = render(<GeneratorUI />);
    await waitFor(() => expect(svcMocks.getPipelines).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(MockWebSocket.instances.length).toBeGreaterThan(0));
    return view;
  };

  it('(1) REST hydration path: adopting a HUMAN_REVIEW session restores the gate', async () => {
    await mountAndAdopt();

    // The component owns the socket — open it, then flush the REST fallback.
    const ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
    await act(async () => {
      ws.onopen?.();
      await Promise.resolve();
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByText('Approve & Continue')).toBeInTheDocument();
    });
    // DiagramInfo arrives via GeneratorUI's own REST poll ladder (getDiagram).
    expect(svcMocks.getDiagram).toHaveBeenCalledWith(SESSION_ID);
    expect(screen.getByTestId('design-review-panel')).toBeInTheDocument();
  });

  it('(2) WS-frame path: an active session_info snapshot restores the gate when REST fails', async () => {
    // Stale backend without /status — the REST fallback must fail gracefully.
    svcMocks.getSessionStatus.mockRejectedValue(new Error('stale backend'));

    await mountAndAdopt();

    const ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
    await act(async () => {
      ws.onopen?.();
      ws.onmessage?.({
        data: JSON.stringify({
          type: 'session_info',
          session_id: SESSION_ID,
          timestamp: new Date().toISOString(),
          data: {
            active: true,
            status: 'human_review',
            message: 'Session is actively running',
            diagram_status: 'ready',
            diagram_artifact_key: 'artifacts/k',
          },
        }),
      });
    });

    await waitFor(() => {
      expect(screen.getByText('Approve & Continue')).toBeInTheDocument();
    });
    expect(screen.getByTestId('design-review-panel')).toBeInTheDocument();
  });

  it('(3) negative pin: no resumable session → no adoption, no socket, no gate', async () => {
    svcMocks.getPipelines.mockResolvedValue({ sessions: [], total: 0, limit: 50, offset: 0 });

    render(<GeneratorUI />);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(svcMocks.getPipelines).toHaveBeenCalledTimes(1);
    expect(MockWebSocket.instances).toHaveLength(0);
    expect(screen.queryByText('Approve & Continue')).not.toBeInTheDocument();
  });
});
