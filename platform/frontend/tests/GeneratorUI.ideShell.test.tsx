// SPDX-License-Identifier: MPL-2.0
/**
 * T9 (IDE Pro campaign) — GeneratorUI integration-wiring pins.
 *
 * R7 — three mount points: ONLY the main (results-stage) mount receives
 *      activityBar + sidebarPanel(DirectoryTree) + ScopedPipelinePanel; the
 *      Runbar is DELETED from the host (T5 cutover). The compact mounts
 *      (REST-review fallback / sessionBinding, h-[60vh]) keep legacy internal
 *      chrome and NO activity bar / pipeline panel — pinned here as a
 *      regression.
 * R6 — the legacy AiSidePanel rail is NOT retired (main mount keeps it).
 * Command bridge — window 'iacgenie:ide-command' events route panel switches,
 *      dock toggle, security scans (plan decision R3: dispatch-only wiring;
 *      the app-mounted palette keeps its own catalog).
 *
 * Mocking scaffolding copied from GeneratorUI.restCodeFallback.test.tsx.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider, type GeneratedFile } from '../types';

const PROJECT_ID = 'proj-ideshell-1';
const LOCAL_MODEL = 'ollama-llama3';
const SESSION_ID = 'wf-ideshell-session-1';

const FILES: GeneratedFile[] = [
  { name: 'main.tf', language: 'hcl', content: 'resource "null_resource" "a" {}\n# sentinel content' },
  { name: 'outputs.tf', language: 'hcl', content: 'output "id" { value = 1 }' },
  // T5 — ansible fixture exercises TWO-dir scoping: site.yml sniffs as a
  // playbook ('- hosts:'/'tasks:') and inventory.ini joins the ansible lane.
  { name: 'site.yml', language: 'yaml', content: '- hosts: all\n  tasks:\n    - name: demo\n      debug:\n        msg: hi\n' },
  { name: 'inventory.ini', language: 'ini', content: '[webservers]\nweb1 ansible_host=10.0.0.1\n' },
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

/** Panel prop capture (Monaco workspace stub). */
const captures = vi.hoisted(() => ({
  panel: undefined as Record<string, unknown> | undefined,
  reset: () => {
    captures.panel = undefined;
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

// Everything else on workflowService stays REAL; only these are doubled.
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
    default: (props: Record<string, unknown>) => {
      captures.panel = props;
      return createElement('div', { 'data-testid': 'workspace-panel-stub' });
    },
  };
});

vi.mock('../pipeline/InlineReviewPanel', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => createElement('div', { 'data-testid': 'inline-review-panel' }),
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

/** RTL rerender signature (same derivation as GeneratorUI.sessionBinding). */
type RerenderFn = ReturnType<typeof render>['rerender'];

/** Mount + kick off a generation so `jobId` becomes non-null. */
const mountAndStart = async () => {
  const view = render(<GeneratorUI />);
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Submit prompt' }));
  });
  return view.rerender satisfies RerenderFn;
};

/** Drive the job to completion so stage === 'results' → MAIN mount renders. */
const completeGeneration = async (rerender: RerenderFn) => {
  wsHarness.snapshot.generatedCode = FILES;
  wsHarness.snapshot.status = 'completed';
  await act(async () => {
    rerender(<GeneratorUI />);
  });
  await waitFor(() => {
    expect(screen.queryByTestId('activity-bar')).not.toBeNull();
  });
};

/** Dispatch one ⌘K palette command through the T7 event bridge. */
const dispatchIdeCommand = async (commandId: string) => {
  await act(async () => {
    window.dispatchEvent(new CustomEvent('iacgenie:ide-command', { detail: { commandId } }));
  });
};

describe('GeneratorUI — T9 IDE shell composition', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', REALISTIC_KEYCLOAK_JWT);

    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: unknown) => {
        const target = String(url);
        if (target.includes('/code')) {
          return jsonResponse({ session_id: SESSION_ID, code: FILES });
        }
        if (target.includes('/security')) {
          return jsonResponse({
            verdict: 'pass',
            findings: [
              {
                scanner: 'checkov',
                check_id: 'CKV_AWS_1',
                severity: 'LOW',
                file: 'main.tf',
                line: 1,
                message: 'Example finding',
              },
            ],
          });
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
      .mockResolvedValue({ success: true, data: { session_id: SESSION_ID, code: FILES } });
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

  it('renders the activity bar + directory tree + scoped pipeline panel on the main (results) mount — and NO Runbar', async () => {
    const rerender = await mountAndStart();
    await completeGeneration(rerender);

    expect(screen.getByTestId('activity-bar')).toBeTruthy();
    // Every planned activity item is present.
    for (const id of ['explorer', 'search', 'scm', 'problems', 'security', 'ai']) {
      expect(screen.getByTestId(`activity-item-${id}`)).toBeTruthy();
    }
    // Rich dock tabs [Terminal|Problems|Security|Output].
    expect(screen.getByTestId('ide-dock-body')).toBeTruthy();

    // T5 cutover — DirectoryTree sidebar with one row per derived directory
    // (flat names synthesize into canonical track dirs: tofu/ + ansible/).
    expect(screen.getByTestId('directory-tree')).toBeTruthy();
    expect(screen.getByTestId('dir-row-tofu/')).toBeTruthy();
    expect(screen.getByTestId('dir-row-ansible/')).toBeTruthy();
    // Scoped tab bar for the default-selected (first) directory.
    expect(screen.getByTestId('scoped-tabbar')).toBeTruthy();
    // Scoped pipeline panel replaces the deleted Runbar.
    expect(screen.getByTestId('scoped-pipeline-panel')).toBeTruthy();
    expect(screen.queryByTestId('runbar')).toBeNull();
  });

  it('main mount renders the panel without internal chrome (always external post-T10)', async () => {
    const rerender = await mountAndStart();
    await completeGeneration(rerender);

    // T10 removed the `chrome` prop — the panel is now ALWAYS external (it no
    // longer renders its own header/ribbon/filetree/dock). No chrome prop is passed.
    expect(captures.panel?.chrome).toBeUndefined();
  });

  it('swaps the visible sidebar panel when an activity item is clicked', async () => {
    const rerender = await mountAndStart();
    await completeGeneration(rerender);

    // Default: explorer → directory-scoped DirectoryTree.
    expect(screen.getByTestId('directory-tree')).toBeTruthy();

    fireEvent.click(screen.getByTestId('activity-item-search'));
    expect(screen.getByTestId('search-panel')).toBeTruthy();

    fireEvent.click(screen.getByTestId('activity-item-scm'));
    expect(screen.getByTestId('scm-panel')).toBeTruthy();

    fireEvent.click(screen.getByTestId('activity-item-security'));
    expect(screen.getByTestId('security-panel')).toBeTruthy();

    fireEvent.click(screen.getByTestId('activity-item-ai'));
    expect(screen.getByTestId('ai-assistant-panel')).toBeTruthy();
  });

  it('routes window iacgenie:ide-command events (panel switch + dock toggle)', async () => {
    const rerender = await mountAndStart();
    await completeGeneration(rerender);

    await dispatchIdeCommand('panel:security');
    expect(screen.getByTestId('security-panel')).toBeTruthy();

    // view:toggle-terminal hides the dock; a second dispatch brings it back.
    await dispatchIdeCommand('view:toggle-terminal');
    expect(screen.queryByTestId('ide-dock-body')).toBeNull();
    await dispatchIdeCommand('view:toggle-terminal');
    expect(screen.getByTestId('ide-dock-body')).toBeTruthy();

    // scan:security triggers the EXISTING scan endpoint.
    await dispatchIdeCommand('scan:security');
    await waitFor(() => {
      const calls = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls.map((c) => String(c[0]));
      expect(calls.some((url) => url.includes(`/api/tofu/${SESSION_ID}/security`))).toBe(true);
    });

    // tofu:approve-apply opens the existing deploy-confirm path.
    await dispatchIdeCommand('tofu:approve-apply');
    expect(screen.getByTestId('deploy-confirm-panel')).toBeTruthy();
  });

  it('R7 regression — the compact sessionBinding mount keeps legacy chrome (no activity bar)', async () => {
    const rerender = await mountAndStart();

    // Files arrive while the job is still live → the h-[60vh] compact mount
    // renders the panel WITHOUT any T9 shell chrome.
    wsHarness.snapshot.generatedCode = FILES;
    await act(async () => {
      rerender(<GeneratorUI />);
    });

    await waitFor(() => {
      expect(screen.getByTestId('workspace-panel-stub')).toBeTruthy();
    });
    expect(screen.queryByTestId('activity-bar')).toBeNull();
    expect(screen.queryByTestId('runbar')).toBeNull();
    // T5 — compact mounts also carry NO scoped chrome/pipeline panel.
    expect(screen.queryByTestId('scoped-pipeline-panel')).toBeNull();
    expect(screen.queryByTestId('directory-tree')).toBeNull();
    expect(captures.panel?.chrome).toBeUndefined();
  });
});
