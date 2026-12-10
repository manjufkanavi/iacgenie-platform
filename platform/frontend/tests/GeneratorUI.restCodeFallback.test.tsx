// SPDX-License-Identifier: MPL-2.0
/**
 * E2E-flow regression pins (generator MONACO starvation + review-gate fragility).
 *
 * F1 — the WS `session_complete` frame is the primary carrier of generated
 *      files, but frames vanish (subscribe race / reconnect / coalescing).
 *      GeneratorUI must therefore PULL GET /api/workflow/<sid>/code whenever it
 *      holds a job id and has no code yet, mapping the payload onto the same
 *      `[{name, content, language}]` shape the socket delivers, without ever
 *      clobbering files the socket DID deliver.
 *
 * F2 — the spec-review gate must key off the OBSERVED raw status only. Gating
 *      it on `interruptModalOpen` (an effect-derived flag watching the very
 *      same flip) meant a late/coalesced status frame swallowed the gate.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider, type GeneratedFile } from '../types';

const PROJECT_ID = 'proj-rest-1';
const LOCAL_MODEL = 'ollama-llama3';
const SESSION_ID = 'wf-rest-session-1';

const REST_FILES: GeneratedFile[] = [
  { name: 'main.tf', language: 'hcl', content: 'resource "null_resource" "a" {}' },
  { name: 'outputs.tf', language: 'hcl', content: 'output "id" { value = 1 }' },
];

const WS_FILES: GeneratedFile[] = [
  { name: 'socket.tf', language: 'hcl', content: '# delivered over the wire' },
];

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
    },
  };
});

/** Panel prop capture (Monaco workspace + inline review gate). */
const captures = vi.hoisted(() => ({
  panel: undefined as { files: GeneratedFile[] } | undefined,
  reviewVisible: false,
  reset: () => {
    captures.panel = undefined;
    captures.reviewVisible = false;
  },
}));

const svcMocks = vi.hoisted(() => ({
  getSessionCode: vi.fn(),
  approvePhase: vi.fn(),
  abortSession: vi.fn(),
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
      error: null,
    };
  },
}));

// Everything else on workflowService stays REAL; only getSessionCode is doubled.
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
    default: () => {
      captures.reviewVisible = true;
      return createElement('div', { 'data-testid': 'inline-review-panel' });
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

describe('GeneratorUI — REST code fallback (F1) + relaxed review gate (F2)', () => {
  beforeEach(() => {
    // Three-segment, >100-char credential on purpose: `ApiClient.request`
    // rejects anything shorter and WIPES the stored token, which would strip
    // the Authorization header this suite asserts on. GeneratorUI now probes
    // GET /api/workflow on mount (reload continuity) through that same client,
    // so the fixture has to look like the real Keycloak JWT it stands in for.
    localStorage.setItem('iacgenie_token', REALISTIC_KEYCLOAK_JWT);

    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: unknown) => {
        const target = String(url);
        if (target.includes('/code')) {
          return jsonResponse({ session_id: SESSION_ID, code: REST_FILES });
        }
        return jsonResponse({});
      })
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
      .mockResolvedValue({ success: true, data: { session_id: SESSION_ID, code: REST_FILES } });
    svcMocks.approvePhase.mockReset().mockResolvedValue({ success: true });
    svcMocks.abortSession.mockReset().mockResolvedValue({ success: true });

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

  it('F1 — pulls persisted files over REST when the socket frame never lands', async () => {
    await mountAndStart();

    await waitForFiles();

    expect(captures.panel?.files.map((f) => f.name)).toEqual(['main.tf', 'outputs.tf']);
    expect(captures.panel?.files[0].content).toBe('resource "null_resource" "a" {}');
    expect(svcMocks.getSessionCode).toHaveBeenCalledWith(SESSION_ID);
  });

  it('F1 — falls back to an authorised raw fetch when the typed service fails', async () => {
    svcMocks.getSessionCode.mockRejectedValue(new Error('api envelope blew up'));

    await mountAndStart();
    await waitForFiles();

    const codeCalls = (globalThis.fetch as any).mock.calls.filter(([url]: [string]) =>
      String(url).includes(`/api/workflow/${SESSION_ID}/code`)
    );
    expect(codeCalls.length).toBeGreaterThan(0);
    expect(codeCalls[0][1]?.headers?.Authorization).toMatch(/^Bearer /);
    expect(captures.panel?.files.map((f) => f.name)).toEqual(['main.tf', 'outputs.tf']);
  });

  it('F1 — never clobbers files the socket already delivered', async () => {
    wsHarness.snapshot.generatedCode = WS_FILES;

    const rerender = await mountAndStart();
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    // Socket already supplied the list ⇒ the REST lane must stay quiet…
    expect(svcMocks.getSessionCode).not.toHaveBeenCalled();
    const codeCalls = (globalThis.fetch as any).mock.calls.filter(([url]: [string]) =>
      String(url).includes('/code')
    );
    expect(codeCalls).toHaveLength(0);

    // …and completion still renders the SOCKET files, unmolested.
    Object.assign(wsHarness.snapshot, { status: 'completed', rawStatus: 'COMPLETED' });
    await act(async () => {
      rerender(<GeneratorUI />);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(captures.panel?.files).toEqual(WS_FILES);
  });

  it('F1 — re-pulls when the raw status enters HUMAN_REVIEW after an empty first pull', async () => {
    // Raw-fetch lane stays empty: only the SECOND service reply may populate.
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: unknown) =>
        String(url).includes('/code')
          ? jsonResponse({ session_id: SESSION_ID, code: [] })
          : jsonResponse({})
      )
    );
    svcMocks.getSessionCode
      .mockResolvedValueOnce({ success: true, data: { session_id: SESSION_ID, code: [] } })
      .mockResolvedValue({ success: true, data: { session_id: SESSION_ID, code: REST_FILES } });

    const rerender = await mountAndStart();
    await act(async () => {
      await Promise.resolve();
    });
    expect(captures.panel).toBeUndefined();

    wsHarness.snapshot.rawStatus = 'HUMAN_REVIEW';
    await act(async () => {
      rerender(<GeneratorUI />);
      await Promise.resolve();
    });

    expect(captures.panel?.files.map((f) => f.name)).toEqual(['main.tf', 'outputs.tf']);
  });

  it('F2 — renders the review gate on HUMAN_REVIEW with zero clarify questions', async () => {
    wsHarness.snapshot.rawStatus = 'HUMAN_REVIEW';
    wsHarness.snapshot.status = 'paused';

    await mountAndStart();

    expect(screen.getByTestId('inline-review-panel')).toBeInTheDocument();
    expect(captures.reviewVisible).toBe(true);
  });

  it('F2 — the gate condition no longer depends on interruptModalOpen', () => {
    const source = readFileSync(path.resolve(process.cwd(), 'GeneratorUI.tsx'), 'utf8');
    const gateIdx = source.indexOf('<InlineReviewPanel');
    expect(gateIdx, 'InlineReviewPanel must still be rendered').toBeGreaterThan(-1);
    const gateCondition = source.slice(Math.max(0, gateIdx - 700), gateIdx);
    expect(gateCondition).toContain("wsRawStatus === 'HUMAN_REVIEW'");
    expect(gateCondition).toContain('clarifyQuestions.length === 0');
    expect(gateCondition).not.toContain('interruptModalOpen &&');
  });
});

/** Flush microtasks until the Monaco stub receives files (or fail fast). */
async function waitForFiles(attempts = 12): Promise<void> {
  for (let i = 0; i < attempts; i += 1) {
    if (captures.panel) return;
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  }
  throw new Error('Monaco workspace never received files from the REST fallback');
}
