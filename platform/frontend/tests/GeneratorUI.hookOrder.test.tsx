// SPDX-License-Identifier: MPL-2.0
/**
 * F2 (kanban t_4eddb739) — React error #310 regression guard.
 *
 * P5a E2E saw "Rendered more hooks than during the previous render" on the
 * FIRST authenticated /generator load: the project store had not hydrated
 * yet, so `currentProjectId` was null and GeneratorUI early-returned BEFORE
 * its rail/stage useMemo block. When hydration landed, the next render
 * executed MORE hooks than the previous one → React #310. A second load was
 * clean because the store was already populated.
 *
 * Fix: the `!currentProjectId` early return now sits below every hook.
 * This test reproduces the transient: mount with NO project, then hydrate
 * the project store and rerender — must not throw, and the generator surface
 * must take over from the "No Project Selected" screen.
 * Mocking scaffolding copied from GeneratorUI.planGate.test.tsx.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider } from '../types';

const PROJECT_ID = 'proj-f2-hookorder';
const SESSION_ID = 'wf-f2-1';

vi.hoisted(() => {
  // no-op; mocks declared below
});

const svcMocks = vi.hoisted(() => ({
  getSessionCode: vi.fn(),
  approvePhase: vi.fn(),
  abortSession: vi.fn(),
  getDiagram: vi.fn(),
  reexportDiagram: vi.fn(),
  getPipelines: vi.fn(),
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
  usePipelineWebSocket: () => ({
    status: 'pending', pipelineState: 'IDLE', rawStatus: '',
    logs: [], setLogs: vi.fn(), connected: false,
    isHumanReview: false, humanReviewReason: null,
    clarifyQuestions: null, setClarifyQuestions: vi.fn(),
    clarifyOptions: undefined, setClarifyOptions: vi.fn(),
    refinedSpec: null, setRefinedSpec: vi.fn(),
    subscribe: vi.fn(), unsubscribe: vi.fn(),
    generatedCode: null, diagramState: null, error: null,
  }),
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
      getPipelines: svcMocks.getPipelines,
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
  // Session-continuity probe finds nothing to adopt — isolated hook-order repro.
  svcMocks.getPipelines.mockReset().mockResolvedValue({ success: true, data: { sessions: [] } });
  planMocks.getTofuPlan.mockReset();
  planMocks.approveTofuPlan.mockReset();
  planMocks.revokeTofuPlan.mockReset();

  // FIRST authenticated load: project store NOT hydrated yet.
  useProjectStore.setState({ currentProjectId: null });
  useAppStore.setState({
    generatorConfig: { model: 'ollama-llama3', provider: CloudProvider.AWS },
    modelConfigs: [], lastGenerationMetadata: null,
    currentProject: null,
  });
});

afterEach(() => { vi.unstubAllGlobals(); });

describe('GeneratorUI — hook-order stability across project-store hydration (React #310, F2/t_4eddb739)', () => {
  it('mounts with no project, then hydrates currentProjectId WITHOUT a hook-count throw', async () => {
    // Pass 1 — pre-hydration: the "No Project Selected" screen renders.
    // (Pre-fix this render executed FEWER hooks than the post-hydration one.)
    const view = render(<GeneratorUI />);
    expect(screen.getByText('No Project Selected')).toBeInTheDocument();

    // Pass 2 — hydration lands (exactly what the first authenticated load did
    // when the crash was observed): same component instance, MORE state now.
    // Pre-fix: React threw #310 "Rendered more hooks than during the previous
    // render" here. Post-fix: clean hand-off to the generator surface.
    expect(() => {
      useProjectStore.setState({ currentProjectId: PROJECT_ID });
      useAppStore.setState({
        currentProject: { id: PROJECT_ID, name: 'P', description: '', cm_tool: 'none' },
      });
    }).not.toThrow();

    await act(async () => {
      view.rerender(<GeneratorUI />);
    });

    expect(screen.queryByText('No Project Selected')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Submit prompt' })).toBeInTheDocument();
  });

  it('renders the full generator surface twice in a row without throwing (second-load parity)', () => {
    useProjectStore.setState({ currentProjectId: PROJECT_ID });
    useAppStore.setState({
      currentProject: { id: PROJECT_ID, name: 'P', description: '', cm_tool: 'none' },
    });
    const view = render(<GeneratorUI />);
    expect(() => view.rerender(<GeneratorUI />)).not.toThrow();
    expect(screen.getByRole('button', { name: 'Submit prompt' })).toBeInTheDocument();
  });
});