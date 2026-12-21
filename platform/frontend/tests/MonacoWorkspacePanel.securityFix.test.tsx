// SPDX-License-Identifier: MPL-2.0
/**
 * P2c -> T10 REALIGNED - mocked-API integration for the security "Fix with AI"
 * story AFTER the internal chrome removal.
 *
 * T10 note: the commissioning button these scenarios clicked ("Fix security
 * problem with AI: …") lived in the ProblemsPane INSIDE the panel's internal
 * bottom dock - deleted chrome. The guarded P2c remediation-proposal loop now
 * lives in the host shell's SecurityPanel (ui/ide/SecurityPanel, T4) with its
 * own coverage; the panel keeps the editor-side half of the contract, which is
 * what this file proves against a fake fetch router:
 *   1. the panel renders NO internal chrome at all (no dock, no ribbon, no
 *       problems pane fix buttons) while the editor keeps rendering;
 *   2. a FAILING security stage still projects its findings into the KEEP-listed
 *       editor marker seam (setModelMarkers) - the operator-visible feed;
 *   3. the editor lightbulb "Fix with AI" command bus (the surviving
 *       commissioning seam) drives the stage-fix review loop against the failed
 *       SECURITY stage - explicit reject leaves every buffer untouched and is
 *       audited (safety doctrine unchanged).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { RunbarState } from '../ui/MonacoWorkspacePanel';
import { COMMAND_FIX_WITH_AI } from '../ui/codeActions';
import type { GeneratedFile } from '../types';

// ---------------------------------------------------------------------------
// Module mocks
// ---------------------------------------------------------------------------

const toastMock = vi.hoisted(() => {
  const success = vi.fn(() => '');
  const error = vi.fn(() => '');
  const loading = vi.fn(() => '');
  const dismiss = vi.fn();
  // The panel's run-edge effect calls bare toast(msg, {icon}) on run edges,
  // so the mocked default export must be CALLABLE (not just a bag of spies).
  const api = Object.assign(vi.fn(() => ''), {
    success,
    error,
    loading,
    dismiss,
    custom: vi.fn(() => ''),
    remove: dismiss,
  });
  return { success, error, api };
});

vi.mock('react-hot-toast', () => ({ __esModule: true, default: toastMock.api }));

// Marker capture + command-bus capture (both seams asserted below).
const markerMock = vi.hoisted(() => ({ calls: [] as Array<[unknown, string, unknown[]]> }));
const commandMock = vi.hoisted(() => ({
  commands: new Map<string, (...args: unknown[]) => void>(),
}));

vi.mock('monaco-editor', () => ({
  __esModule: true,
  languages: {
    getLanguages: () => [],
    register: () => undefined,
    setMonarchTokensProvider: () => undefined,
    setLanguageConfiguration: () => undefined,
    registerCodeActionProvider: () => ({ dispose: () => undefined }),
  },
  editor: {
    registerCommand: (id: string, fn: (...args: unknown[]) => void) => {
      commandMock.commands.set(id, fn);
    },
    defineTheme: () => undefined,
    setModelMarkers: (model: unknown, owner: string, markers: unknown[]) => {
      markerMock.calls.push([model, owner, markers]);
    },
    setModelLanguage: () => undefined,
    setTheme: () => undefined,
    getModel: () => null,
    getModels: () => [],
    createModel: () => ({
      getValue: () => '',
      setValue: () => undefined,
      dispose: () => undefined,
    }),
    createDiffEditor: () => ({
      dispose: () => undefined,
      setModel: () => undefined,
    }),
    setColorTheme: () => undefined,
  },
  // handleEditorDidMount binds Cmd/Ctrl+S with these - the editor stub below
  // DOES fire onMount, so the constants must exist.
  KeyMod: { CtrlCmd: 2048 },
  KeyCode: { KeyS: 46 },
}));

// The editor stub FIRES onMount with a harness-owned fake editor so the
// KEEP-listed marker seam is observable.
vi.mock('@monaco-editor/react', async () => {
  const { createElement, useEffect } = await import('react');
  const MonacoStub = (props: { onMount?: (editor: unknown, monaco: unknown) => void }) => {
    useEffect(() => {
      const g = globalThis as Record<string, unknown>;
      const harness = g.__secEditorHarness as { mounted: boolean } | undefined;
      if (harness && !harness.mounted) {
        harness.mounted = true;
        props.onMount?.(g.__secFakeEditor, {});
      }
    }, []);
    return createElement('div', { 'data-testid': 'monaco-stub' });
  };
  return { __esModule: true, default: MonacoStub, DiffEditor: MonacoStub, loader: { config: vi.fn() } };
});

vi.mock('@/workflowService', () => {
  const getFileContent = vi.fn(async () => '');
  return { __esModule: true, workflowService: { getFileContent }, default: { getFileContent } };
});

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const SID = 'sess-sec-t10';
const PROJECT_ID = 'proj-1';
const TOKEN = 'test.jwt.token';

const OLD_CONTENT = 'resource "aws_s3_bucket" "b" { acl = "public-read" }\n';
const MAIN_TF: GeneratedFile = {
  name: 'main.tf',
  language: 'hcl',
  content: OLD_CONTENT,
};

const FINDING_MESSAGE = 'S3 bucket is publicly read';

const SECURITY_FAIL_BODY = {
  stage: 'security',
  verdict: 'fail',
  findings: [
    {
      scanner: 'checkov',
      check_id: 'CKV_AWS_20',
      severity: 'HIGH',
      file: 'main.tf',
      line: 1,
      message: FINDING_MESSAGE,
    },
  ],
  severity_counts: { HIGH: 1 },
  meta: {},
  warnings: [],
  reasons: [],
  session_id: SID,
  blocking: false,
};

const BASE_RESULT = {
  attempt: 1,
  stdout_tail: '',
  stderr_tail: '',
  diagnostics: [],
  artifacts: {},
  log_ref: `/workspace/sandboxes/_logs/${SID}/tofu_fmt.log`,
  session_id: SID,
  files_saved: 0,
};

const STAGE_RESULT: Record<string, Record<string, unknown>> = {
  fmt: { ...BASE_RESULT, stage: 'fmt', exit_code: 0, ok: true, duration_ms: 18 },
  init: { ...BASE_RESULT, stage: 'init', exit_code: 0, ok: true, duration_ms: 45 },
  validate: { ...BASE_RESULT, stage: 'validate', exit_code: 0, ok: true, duration_ms: 31 },
  security: SECURITY_FAIL_BODY,
  plan: { ...BASE_RESULT, stage: 'plan', exit_code: 0, ok: true, duration_ms: 121 },
  apply: { ...BASE_RESULT, stage: 'apply', exit_code: 0, ok: true, duration_ms: 900 },
};

const proposalBody = () => ({
  proposal_id: 'sf-sec-1',
  hunks: [{ file: 'main.tf', hunk_text: '@@ -1,1 +1,1 @@\n-acl = "public-read"\n+acl = "private"', base_sha: 'sha-base' }],
  attempt: 1,
  max_attempts: 3,
});

const jsonResponse = (status: number, body: unknown): Promise<Response> => {
  const text = JSON.stringify(body);
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    headers: { get: (name: string) => (name.toLowerCase() === 'retry-after' ? '30' : null) },
    json: () => Promise.resolve(body),
    text: () => Promise.resolve(text),
  }) as unknown as Promise<Response>;
};

interface CallRecord { url: string; method: string; body?: any; }

const route = (url: string, method: string): Promise<Response> => {
  // Explicit accept-time save flush (never exercised on the reject path).
  if (method === 'POST' && url.includes('/api/code/save')) {
    return jsonResponse(200, {});
  }

  const marker = url.indexOf('/api/tofu/');
  if (marker >= 0) {
    const path = url.slice(marker);

    // T8 - the stage-fix commissioning endpoint (surviving loop).
    if (method === 'POST' && path.endsWith('/stage-fixes')) {
      return jsonResponse(200, proposalBody());
    }

    if (method === 'GET' && path.endsWith('/status')) {
      return jsonResponse(200, {
        session_id: SID,
        workspace_exists: true,
        file_count: 1,
        files: ['main.tf'],
        runs: [],
        snapshots: [],
        last_stage: null,
        runner: { workspace_root: '/workspace/sandboxes', max_concurrency: 4 },
      });
    }
    if (method === 'GET' && path.endsWith('/plan')) {
      return jsonResponse(404, { detail: 'No plan recorded for this session.' });
    }
    if (/\/sim-[a-z-]+\/?$/.test(path)) return jsonResponse(404, { detail: 'not found' });

    const stage = /(fmt|init|validate|security|plan|apply)$/.exec(path)?.[1];
    if (stage) return jsonResponse(200, STAGE_RESULT[stage]);
  }

  // Anything unrelated (repositories, model configs…) is benign plumbing.
  return jsonResponse(200, {});
};

const installFetch = (): CallRecord[] => {
  const calls: CallRecord[] = [];
  const impl = vi.fn((input: unknown, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : String(input);
    const method = (init?.method || 'GET').toUpperCase();
    let body: any;
    try {
      body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
    } catch {
      body = undefined;
    }
    calls.push({ url, method, body });
    return route(url, method);
  });
  vi.stubGlobal('fetch', impl);
  return calls;
};

const callsTo = (calls: CallRecord[], needle: string, method?: string) =>
  calls.filter((call) => call.url.includes(needle) && (!method || call.method === method));

// ---------------------------------------------------------------------------
// Rendering + seam helpers
// ---------------------------------------------------------------------------

const onAddLog = vi.fn();
const onRunbar = vi.fn();
let stageNonce = 0;

const panelJsx = (runStageRequest?: { stageId: string; nonce: number }) => (
  <MonacoWorkspacePanel
    workspaceId={SID}
    projectId={PROJECT_ID}
    files={[MAIN_TF]}
    selectedFile={MAIN_TF}
    onFileSelect={vi.fn()}
    onAddLog={onAddLog}
    onRunbarStateChange={onRunbar}
    {...(runStageRequest ? { runStageRequest } : {})}
  />
);

const renderPanel = () => {
  stageNonce = 0;
  return render(panelJsx());
};

const runStageViaSeam = async (
  rerender: (ui: React.ReactElement) => void,
  stageId: string,
  expectedStatus = 'success'
) => {
  stageNonce += 1;
  rerender(panelJsx({ stageId, nonce: stageNonce }));
  await waitFor(() => {
    const last = onRunbar.mock.calls.at(-1)?.[0] as RunbarState | undefined;
    expect(last?.stageStates[stageId]?.status).toBe(expectedStatus);
  }, { timeout: 4000 });
};

/** Chain the prerequisites so the security stage runs, then FAIL it. */
const runChainToFailingSecurity = async (rerender: (ui: React.ReactElement) => void) => {
  for (const stage of ['format', 'init', 'validate']) {
    await runStageViaSeam(rerender, stage);
  }
  await runStageViaSeam(rerender, 'security', 'failed');
};

/** Commission "Fix with AI" through the editor lightbulb command bus. */
const fireFixWithAi = () => {
  const cmd = commandMock.commands.get(COMMAND_FIX_WITH_AI);
  if (!cmd) throw new Error('iacgenie.fixWithAI command was never registered');
  act(() => {
    cmd(FINDING_MESSAGE, {
      severity: 8,
      message: FINDING_MESSAGE,
      startLineNumber: 1,
      startColumn: 1,
    });
  });
};

const logMessages = (): string[] =>
  onAddLog.mock.calls.map((call) => String(call[0]?.message ?? ''));

// --- Fake editor harness -----------------------------------------------------

const buildFakeEditor = () => ({
  getModel: () => ({ getLineCount: () => 25, getLineMaxColumn: () => 120, getVersionId: () => 7 }),
  getValue: () => MAIN_TF.content,
  addCommand: vi.fn(),
  onDidChangeModelContent: vi.fn(() => ({ dispose: vi.fn() })),
  onDidDispose: vi.fn(),
  setPosition: vi.fn(),
  revealLineInCenter: vi.fn(),
  revealRangeInCenter: vi.fn(),
  focus: vi.fn(),
  createDecorationsCollection: vi.fn(() => ({ set: vi.fn(() => [] as string[]), clear: vi.fn() })),
});

// ---------------------------------------------------------------------------
// Suite
// ---------------------------------------------------------------------------

describe('MonacoWorkspacePanel — security findings after T10 chrome removal', () => {
  let originalScrollTo: typeof window.scrollTo;

  beforeEach(() => {
    localStorage.setItem('iacgenie_token', TOKEN);
    originalScrollTo = window.scrollTo;
    window.scrollTo = (() => undefined) as typeof window.scrollTo;
    onAddLog.mockClear();
    onRunbar.mockClear();
    markerMock.calls.length = 0;
    stageNonce = 0;
    toastMock.success.mockClear();
    toastMock.error.mockClear();
    (globalThis as Record<string, unknown>).__secEditorHarness = { mounted: false };
    (globalThis as Record<string, unknown>).__secFakeEditor = buildFakeEditor();
    // The supplementary WS mirror must never dial out from jsdom; REST is truth.
    vi.stubGlobal('WebSocket', undefined);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.scrollTo = originalScrollTo;
    localStorage.clear();
    delete (globalThis as Record<string, unknown>).__secEditorHarness;
    delete (globalThis as Record<string, unknown>).__secFakeEditor;
  });

  it('(a) renders NO internal chrome — no dock/ribbon/problems-pane fix buttons; editor stays', () => {
    installFetch();
    renderPanel();

    expect(screen.getByTestId('monaco-stub')).toBeInTheDocument();
    expect(screen.queryAllByTestId(/^dock-pane-tab-/)).toHaveLength(0);
    expect(screen.queryByTestId('ide-bottom-dock')).toBeNull();
    expect(screen.queryByTestId('pipeline-ribbon')).toBeNull();
    expect(screen.queryByTestId('header-problems-badge')).toBeNull();
    // The former commissioning affordance is gone for good.
    expect(
      screen.queryByRole('button', { name: `Fix security problem with AI: ${FINDING_MESSAGE}` })
    ).toBeNull();
  });

  it('(b) a failing security stage still feeds the editor marker seam (setModelMarkers)', async () => {
    installFetch();
    const { rerender } = renderPanel();

    await runChainToFailingSecurity(rerender);

    await waitFor(() => {
      const painted = markerMock.calls.flatMap(([, , markers]) => markers as Array<{ message?: string }>);
      expect(painted.some((marker) => String(marker.message ?? '').includes(FINDING_MESSAGE))).toBe(true);
    });
  });

  it('(c) lightbulb Fix-with-AI commissions the stage-fix loop on the failed SECURITY stage; explicit Reject audits and leaves buffers untouched', async () => {
    const calls = installFetch();
    const { rerender } = renderPanel();

    await runChainToFailingSecurity(rerender);
    fireFixWithAi();

    // The surviving loop: StageFixProposalCard for the failed security stage.
    await screen.findByTestId('stagefix-card');
    const fixCalls = callsTo(calls, '/stage-fixes', 'POST');
    expect(fixCalls.length).toBeGreaterThanOrEqual(1);
    expect(fixCalls[0]!.body.stage).toBe('security');
    expect(fixCalls[0]!.body.file_path).toBe('main.tf');

    // Explicit Reject: audited refusal, ZERO saves, buffer untouched.
    fireEvent.click(screen.getByTestId('stagefix-reject'));
    await waitFor(() => expect(screen.queryByTestId('stagefix-card')).toBeNull());
    expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(0);
    expect(MAIN_TF.content).toBe(OLD_CONTENT);
    expect(
      logMessages().some((m) => m.includes('rejected') && m.includes('buffer unchanged'))
    ).toBe(true);
  }, 30000);
});
