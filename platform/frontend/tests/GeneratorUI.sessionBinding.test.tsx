// SPDX-License-Identifier: MPL-2.0
/**
 * GT-3 PART 3/3 — the two Generator-side contracts that parts 1-2 shipped, pinned
 * against the REAL root `GeneratorUI.tsx` (NOT the dead `components/GeneratorUI.tsx`
 * duplicate that no route imports).
 *
 * CONTRACT 1 — session binding
 *   `startGeneration` hands back one id (`job_id` === `session_id`, i.e. the backend
 *   build_id). GeneratorUI parks it in `jobId`, feeds THAT value to
 *   `usePipelineWebSocket(jobId)` and forwards it to the workspace as
 *   `workspaceId={jobId || lastCompletedJobId || undefined}`. On completion the
 *   job-clearing effect moves the very same id into `lastCompletedJobId` and nulls
 *   `jobId`, so the tofu stage rail keeps hammering /api/tofu/<sid>/* for the LIVE
 *   session instead of minting a second, ownerless one.
 *
 * CONTRACT 2 — stage-named Fix-with-AI
 *   `onFixWithAi(stageId, errorLog)` pre-fills the chat bar with the LOWERCASED
 *   stage label (LABELS[...] ?? stageId, lowercased), the product name "OpenTofu",
 *   the selected file name and the untouched server error text.
 *
 * Documented narrowing (why CONTRACT 1 is proven from two angles):
 *   The real component only mounts `MonacoWorkspacePanel` once `generatedCode` is
 *   non-empty (GeneratorUI.tsx guards it with `generatedCode.length > 0`), and that
 *   state lands in the SAME batch that clears `jobId`. Consequently there is no
 *   instant at which the panel is mounted *and* `jobId` is still set — the
 *   "while running" leg is therefore pinned observably through the session id the
 *   component hands to `usePipelineWebSocket` during the run (identical value
 *   source), while the "survives completion" leg is pinned through the captured
 *   panel props. Neither the geminiService start call nor the workspaceId
 *   expression is stubbed or reimplemented — they are the subject under test.
 *
 * Stubbed siblings (all outside the pinned surface): geminiService, the pipeline
 * websocket hook, MonacoWorkspacePanel, AiChatPromptBar, PromptCanvas.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider, type GeneratedFile } from '../types';

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const PROJECT_ID = 'proj-1';
const LOCAL_MODEL = 'ollama-llama3';
/** The single id the whole contract revolves around. */
const SESSION_ID = 'wf-session-1';
const VALIDATE_ERROR = 'Reference to undeclared input variable "vpc_cidr"';
const GENERATED_FILES: GeneratedFile[] = [
  { name: 'main.tf', language: 'hcl', content: 'resource "null_resource" "x" {}' },
];

// ---------------------------------------------------------------------------
// Harnesses (hoisted so the vi.mock factories below can close over them safely)
// ---------------------------------------------------------------------------

interface WsLogLine {
  stage: string;
  status: 'running' | 'success' | 'error' | 'retrying';
  message: string;
  timestamp: string;
}

/** Mutable websocket snapshot. Read AFRESH on every hook invocation (see mock). */
const wsHarness = vi.hoisted(() => {
  const snapshot = {
    status: 'pending',
    rawStatus: '',
    logs: [] as WsLogLine[],
    connected: false,
    clarifyQuestions: null as string[] | null,
    clarifyOptions: undefined as unknown,
    setClarifyQuestions: vi.fn(),
    refinedSpec: undefined as string | undefined,
    generatedCode: null as GeneratedFile[] | null,
  };
  return {
    snapshot,
    /** Every session id GeneratorUI passed to usePipelineWebSocket, in order. */
    sessionIds: [] as Array<string | null>,
    reset: () => {
      snapshot.status = 'pending';
      snapshot.rawStatus = '';
      snapshot.logs = [];
      snapshot.connected = false;
      snapshot.clarifyQuestions = null;
      snapshot.clarifyOptions = undefined;
      snapshot.refinedSpec = undefined;
      snapshot.generatedCode = null;
      snapshot.setClarifyQuestions.mockClear();
      wsHarness.sessionIds.length = 0;
    },
  };
});

interface CapturedPanelProps {
  files: GeneratedFile[];
  selectedFile: GeneratedFile | null;
  onFileSelect: (file: GeneratedFile) => void;
  workspaceId?: string;
  onAddLog: (log: unknown) => void;
  onFixWithAi: (stageId: string, errorLog: string) => void;
  gitRepos: unknown[];
}

/** Prop capture for the workspace panel: last render wins, history kept for audits. */
const panelCapture = vi.hoisted(() => ({
  last: undefined as CapturedPanelProps | undefined,
  history: [] as CapturedPanelProps[],
  reset: () => {
    panelCapture.last = undefined;
    panelCapture.history.length = 0;
  },
}));

/** geminiService doubles — only `startGeneration` outcome matters to the contract. */
const geminiMocks = vi.hoisted(() => ({
  startGeneration: vi.fn(),
  pollGenerationStatus: vi.fn(),
  downloadProject: vi.fn(),
  submitClarifyAnswer: vi.fn(),
}));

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

vi.mock('../hooks/usePipelineWebSocket', () => ({
  __esModule: true,
  usePipelineWebSocket: (pipelineId: string | null) => {
    // Recording the argument is what lets us observe the live session id mid-run.
    wsHarness.sessionIds.push(pipelineId);
    const snap = wsHarness.snapshot; // <-- rebuilt from the holder on EVERY call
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
    default: (props: CapturedPanelProps) => {
      panelCapture.history.push(props);
      panelCapture.last = props;
      return createElement('div', { 'data-testid': 'workspace-panel-stub' });
    },
  };
});

vi.mock('../ui/AiChatPromptBar', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: ({ value }: { value: string }) =>
      createElement('div', { 'data-testid': 'prompt-bar' }, value),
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

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

type RerenderFn = ReturnType<typeof render>['rerender'];

/** Renders the real GeneratorUI and clicks Generate until startGeneration settles. */
const mountAndStart = async () => {
  const view = render(<GeneratorUI />);
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Submit prompt' }));
  });
  return view.rerender satisfies RerenderFn;
};

/** Flips the socket snapshot to "completed" and re-renders so effects re-fire. */
const completeOverSocket = async (rerender: RerenderFn) => {
  Object.assign(wsHarness.snapshot, {
    status: 'completed',
    rawStatus: 'COMPLETED',
    connected: true,
    generatedCode: GENERATED_FILES,
  });
  await act(async () => {
    rerender(<GeneratorUI />);
  });
};

/** Drives the panel's own callback and returns the resulting chat-bar pre-fill. */
const triggerFixWithAi = (stageId: string, errorLog: string) => {
  const panel = panelCapture.last;
  expect(panel, 'workspace panel must be mounted before Fix-with-AI can fire').toBeDefined();
  act(() => {
    panel!.onFixWithAi(stageId, errorLog);
  });
  return screen.getByTestId('prompt-bar').textContent ?? '';
};

// ---------------------------------------------------------------------------
// Suite
// ---------------------------------------------------------------------------

describe('GT-3 — Generator session binding + stage-named Fix-with-AI', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test.jwt.token');

    // Benign 200 for the incidental endpoints (/api/git-repositories/*, /api/model-configs/*).
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: unknown) => ({
        ok: true,
        status: 200,
        json: async () => ({}),
        text: async () => '',
      }))
    );

    geminiMocks.startGeneration.mockReset();
    geminiMocks.pollGenerationStatus.mockReset();
    geminiMocks.downloadProject.mockReset();
    geminiMocks.submitClarifyAnswer.mockReset();
    geminiMocks.startGeneration.mockResolvedValue({ job_id: SESSION_ID, session_id: SESSION_ID });
    geminiMocks.pollGenerationStatus.mockResolvedValue({ status: 'completed', logs: [], code: [] });
    geminiMocks.downloadProject.mockResolvedValue(undefined);
    geminiMocks.submitClarifyAnswer.mockResolvedValue(undefined);

    wsHarness.reset();
    panelCapture.reset();

    // Seed the stores BEFORE render: no currentProjectId ⇒ "No project selected" early return.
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

  it('GT-3 CONTRACT 1 — startGeneration\'s session id is the id wired to the live pipeline while the job runs', async () => {
    await mountAndStart();

    // The component asked geminiService to start, for THIS project and model.
    expect(geminiMocks.startGeneration).toHaveBeenCalledTimes(1);
    const [promptArg, modelArg, , projectArg] = geminiMocks.startGeneration.mock.calls[0];
    expect(String(promptArg)).toContain('EKS');
    expect(modelArg).toBe(LOCAL_MODEL);
    expect(projectArg).toBe(PROJECT_ID);

    // …and the id it answered with is the session the pipeline is attached to.
    expect(wsHarness.sessionIds).toContain(SESSION_ID);

    // Honest snapshot of the mid-run DOM: the workspace panel is not mounted yet
    // because the real component gates it on `generatedCode.length > 0` (see header).
    expect(screen.queryByTestId('workspace-panel-stub')).toBeNull();
    expect(panelCapture.history).toHaveLength(0);

    // Sanity for the next leg: the run is still open, so nothing has been recycled.
    expect(wsHarness.sessionIds[wsHarness.sessionIds.length - 1]).toBe(SESSION_ID);
  });

  it('GT-3 CONTRACT 1 — the workspace panel binds that exact session id and keeps it after jobId is nulled', async () => {
    const rerender = await mountAndStart();
    await completeOverSocket(rerender);

    // Bound to the very id startGeneration produced …
    await waitFor(() => expect(panelCapture.last?.workspaceId).toBe(SESSION_ID));
    expect(panelCapture.last?.files).toEqual(GENERATED_FILES);
    expect(panelCapture.last?.selectedFile?.name).toBe('main.tf');

    // … and it SURVIVES the hand-off: the socket is now detached (jobId cleared)
    // while the panel still talks to the same workflow session.
    expect(wsHarness.sessionIds[wsHarness.sessionIds.length - 1]).toBeNull();
    expect(panelCapture.last?.workspaceId).toBe(SESSION_ID);

    // No render of the panel ever saw a foreign or missing session id.
    expect(panelCapture.history.length).toBeGreaterThan(0);
    for (const snapshot of panelCapture.history) {
      expect(snapshot.workspaceId).toBe(SESSION_ID);
    }
  });

  it('GT-3 CONTRACT 2 — Fix-with-AI pre-fill carries the lowercased stage name, OpenTofu, the file and the raw error', async () => {
    const rerender = await mountAndStart();
    await completeOverSocket(rerender);
    await waitFor(() => expect(panelCapture.last?.workspaceId).toBe(SESSION_ID));

    const preFill = triggerFixWithAi('validate', VALIDATE_ERROR);

    expect(preFill).toMatch(/^Fix the OpenTofu validate error in main\.tf:/);
    expect(preFill).toContain('validate');
    expect(preFill).toContain('OpenTofu');
    expect(preFill).toContain('main.tf');
    expect(preFill).toContain(VALIDATE_ERROR);
  });

  it('GT-3 CONTRACT 2 — negative control: an unmapped stage id is echoed verbatim, never dressed up as a label', async () => {
    const rerender = await mountAndStart();
    await completeOverSocket(rerender);
    await waitFor(() => expect(panelCapture.last?.workspaceId).toBe(SESSION_ID));

    const preFill = triggerFixWithAi('fmt', 'bad format');

    // "format" survives because the SERVER TEXT mentions it …
    expect(preFill).toContain('format');
    // … not because LABELS knows `fmt` (its key is `format`), so the raw id stands in.
    expect(preFill).toMatch(/Fix the OpenTofu fmt error in main\.tf:/);
    expect(preFill).not.toContain('Fix the OpenTofu Format');
  });
});
