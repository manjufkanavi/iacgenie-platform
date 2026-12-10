// SPDX-License-Identifier: MPL-2.0
/**
 * Reload-continuity pin — GeneratorUI must RE-ATTACH to the session that
 * outlived the tab instead of stranding the user on the intro screen.
 *
 * `jobId` is component-local, so a reload / tab recycle used to drop the live
 * session pointer while the backend pipeline kept running underneath (observed
 * live: sessions parked at HUMAN_REVIEW / CODING became unreachable from
 * /generator). The mount-time probe asks the USER-SCOPED list endpoint
 * (GET /api/workflow via `workflowService.getPipelines`) for the freshest
 * ACTIVE row and pushes that id through the same `setJobId` path
 * handleGenerate uses — so `usePipelineWebSocket(jobId)` and every downstream
 * status / phase / review-gate effect pick it up untouched.
 *
 * Contract pinned here: the NEWEST resumable row wins regardless of the order
 * the API happened to return it in, and terminal rows (COMPLETED / ABORTED)
 * are never adopted no matter how recently they were touched.
 *
 * Doubles (everything outside the pinned surface): geminiService, the pipeline
 * websocket hook, workflowService.getPipelines, MonacoWorkspacePanel,
 * AiChatPromptBar, PromptCanvas, InlineReviewPanel.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider, type GeneratedFile } from '../types';

const PROJECT_ID = 'proj-continuity';

// ---------------------------------------------------------------------------
// Harnesses (hoisted so the vi.mock factories below can close over them)
// ---------------------------------------------------------------------------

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
    refinedSpec: undefined as string | undefined,
    generatedCode: null as GeneratedFile[] | null,
  };
  return {
    snapshot,
    /** Every session id GeneratorUI handed to usePipelineWebSocket, in order. */
    sessionIds: [] as Array<string | null>,
    reset: () => {
      snapshot.status = 'pending';
      snapshot.rawStatus = '';
      snapshot.logs = [];
      snapshot.connected = true;
      snapshot.clarifyQuestions = null;
      snapshot.clarifyOptions = undefined;
      snapshot.refinedSpec = undefined;
      snapshot.generatedCode = null;
      snapshot.setClarifyQuestions.mockClear();
      wsHarness.sessionIds.length = 0;
    },
  };
});

/** workflowService double — only the list endpoint feeds this contract. */
const svcMocks = vi.hoisted(() => ({
  getPipelines: vi.fn(),
}));

const geminiMocks = vi.hoisted(() => ({
  startGeneration: vi.fn(),
  pollGenerationStatus: vi.fn(),
  downloadProject: vi.fn(),
  submitClarifyAnswer: vi.fn(),
}));

const reviewGate = vi.hoisted(() => ({ visible: false, reset: () => { reviewGate.visible = false; } }));

// ---------------------------------------------------------------------------
// Module mocks
// ---------------------------------------------------------------------------

vi.mock('../services/geminiService', () => ({
  __esModule: true,
  startGeneration: geminiMocks.startGeneration,
  pollGenerationStatus: geminiMocks.pollGenerationStatus,
  downloadProject: geminiMocks.downloadProject,
  submitClarifyAnswer: geminiMocks.submitClarifyAnswer,
}));

// Everything else on workflowService stays REAL; only the list is doubled.
vi.mock('../services/workflowService', async () => {
  const actual = await vi.importActual<typeof import('../services/workflowService')>(
    '../services/workflowService'
  );
  return {
    ...actual,
    workflowService: { ...actual.workflowService, getPipelines: svcMocks.getPipelines },
  };
});

vi.mock('../hooks/usePipelineWebSocket', () => ({
  __esModule: true,
  usePipelineWebSocket: (pipelineId: string | null) => {
    // Recording the argument is how adoption becomes observable.
    wsHarness.sessionIds.push(pipelineId);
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
      error: null,
    };
  },
}));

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

vi.mock('../pipeline/InlineReviewPanel', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => {
      reviewGate.visible = true;
      return createElement('div', { 'data-testid': 'inline-review-panel' });
    },
  };
});

// ---------------------------------------------------------------------------
// Fixture — DELIBERATELY unordered: positional luck must not carry the day.
// Timestamps are POSIX seconds, the flavour Session.to_dict() actually emits.
// ---------------------------------------------------------------------------

const ADOPTED_SESSION_ID = 'sess-newest-active';
const SESSION_PAGE = [
  { id: 'sess-finished-later', status: 'COMPLETED', created_at: 1_000, updated_at: 9_000 },
  { id: 'sess-aborted-latest', status: 'ABORTED', created_at: 1_000, updated_at: 8_000 },
  { id: 'sess-coding-older', status: 'CODING', created_at: 1_000, updated_at: 2_000 },
  { id: ADOPTED_SESSION_ID, status: 'HUMAN_REVIEW', created_at: 1_000, updated_at: 5_000 },
];

// ---------------------------------------------------------------------------
// Suite
// ---------------------------------------------------------------------------

describe('GeneratorUI — reload continuity (adopts the newest live session)', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test.jwt.token');

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        status: 200,
        json: async () => ({}),
        text: async () => '',
      }))
    );

    svcMocks.getPipelines.mockReset().mockResolvedValue({
      success: true,
      data: { sessions: SESSION_PAGE, total: SESSION_PAGE.length, limit: 50, offset: 0 },
    });
    geminiMocks.startGeneration.mockReset().mockResolvedValue({ job_id: 'ignored', session_id: 'ignored' });
    geminiMocks.pollGenerationStatus.mockReset().mockResolvedValue({ status: 'running', logs: [], code: [] });
    geminiMocks.downloadProject.mockReset().mockResolvedValue(undefined);
    geminiMocks.submitClarifyAnswer.mockReset().mockResolvedValue(undefined);

    wsHarness.reset();
    reviewGate.reset();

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

  it('adopts the MOST RECENT active session on mount and ignores COMPLETED ones', async () => {
    // Fresh mount === the page came back from a reload with jobId still null.
    const view = render(<GeneratorUI />);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    // The probe went to the user-scoped list endpoint exactly once …
    expect(svcMocks.getPipelines).toHaveBeenCalledTimes(1);

    // … and the id it adopted is the one the live pipeline is attached to.
    expect(wsHarness.sessionIds).toContain(ADOPTED_SESSION_ID);

    // Terminal rows lose even when they are the newest thing in the page.
    expect(wsHarness.sessionIds).not.toContain('sess-finished-later');
    expect(wsHarness.sessionIds).not.toContain('sess-aborted-latest');

    // Adoption is sticky, not chatty: no repeat probe once the latch is set.
    await act(async () => {
      view.rerender(<GeneratorUI />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(svcMocks.getPipelines).toHaveBeenCalledTimes(1);

    // Proof the reattached session is USABLE: the review gate the operator lost
    // on reload renders again against it.
    Object.assign(wsHarness.snapshot, { rawStatus: 'HUMAN_REVIEW', status: 'waiting' });
    await act(async () => {
      view.rerender(<GeneratorUI />);
    });
    expect(reviewGate.visible).toBe(true);
    expect(screen.getByTestId('inline-review-panel')).toBeTruthy();
  });
});
