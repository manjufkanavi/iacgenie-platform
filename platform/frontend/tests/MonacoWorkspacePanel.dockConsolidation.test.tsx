// SPDX-License-Identifier: MPL-2.0
/**
 * T10 REWRITE (was: T5 dock consolidation + PipelineRibbon, risk R9) —
 * the panel-internal dock/ribbon/header were DELETED; the host shell owns
 * those regions since T9. What this file proves now:
 *   (a) the panel renders NO internal chrome at all (no dock tabs, no ribbon,
 *       no header badge, no file tree) while the editor keeps rendering;
 *   (b) the surviving run-edge behaviours still hold WITHOUT the dock to
 *       "steal" a tab from: a failing stage fires exactly ONE toast on the
 *       failed edge, and the Runbar seam (onRunbarStateChange) reflects the
 *       failure (replaces the retired data-pulse counter);
 *   (c) the failing diagnostics still feed the EDITOR marker pipeline
 *       (setModelMarkers) — the segmented-count intent survives as the marker
 *       feed instead of the retired dock badge.
 *
 * Harness cribbed from tests/MonacoWorkspacePanel.stageFix.test.tsx: REAL
 * MonacoWorkspacePanel + REAL useStageRuns against a fake fetch router, with
 * stages driven through the T8 runStageRequest nonce seam (the chips it used
 * to drive were internal chrome).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { RunbarState } from '../ui/MonacoWorkspacePanel';
import type { GeneratedFile } from '../types';

// --- Module mocks (same factories as the other panel suites) ----------------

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

// Marker capture: the panel paints editor gutter markers via setModelMarkers;
// (c) below asserts the failing diagnostics reach that KEEP-listed seam.
const markerMock = vi.hoisted(() => ({ calls: [] as Array<[unknown, string, unknown[]]> }));

vi.mock('monaco-editor', () => ({
  __esModule: true,
  languages: {
    getLanguages: () => [],
    register: () => undefined,
    setMonarchTokensProvider: () => undefined,
    setLanguageConfiguration: () => undefined,
    registerCodeActionProvider: () => undefined,
  },
  editor: {
    defineTheme: () => undefined,
    setModelMarkers: (model: unknown, owner: string, markers: unknown[]) => {
      markerMock.calls.push([model, owner, markers]);
    },
    getModel: () => null,
    getModels: () => [],
    createModel: () => null,
    setColorTheme: () => undefined,
    setModelLanguage: () => undefined,
  },
  // handleEditorDidMount binds Cmd/Ctrl+S with these — the editor stub below
  // DOES fire onMount, so the constants must exist.
  KeyMod: { CtrlCmd: 2048 },
  KeyCode: { KeyS: 46 },
}));

// The editor stub FIRES onMount with a harness-owned fake editor so the
// KEEP-listed marker seam (setModelMarkers with a real model) is observable.
vi.mock('@monaco-editor/react', async () => {
  const { createElement, useEffect } = await import('react');
  const MonacoStub = (props: { onMount?: (editor: unknown, monaco: unknown) => void }) => {
    useEffect(() => {
      const g = globalThis as Record<string, unknown>;
      const harness = g.__dockEditorHarness as { mounted: boolean } | undefined;
      if (harness && !harness.mounted) {
        harness.mounted = true;
        props.onMount?.(g.__dockFakeEditor, {});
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

// --- Fixtures ---------------------------------------------------------------

const SID = 'dock-t10-job';
const TOKEN = 'test.jwt.token';

const MAIN_TF: GeneratedFile = {
  name: 'main.tf',
  language: 'hcl',
  content: 'resource "null_resource" "one" {}\n',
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

const FMT_FAIL_BODY = {
  ...BASE_RESULT,
  stage: 'fmt',
  exit_code: 1,
  ok: false,
  stderr_tail: 'hclfmt: unexpected token "resource"',
  duration_ms: 9,
  // Diagnostics feed the marker pipeline so (c) can prove the survival.
  diagnostics: [
    { severity: 'error', message: 'Reference to undeclared variable "aws_subnet.id"', file: 'main.tf', line: 3, column: 5, snippet: 'subnet_id = aws_subnet.id' },
    { severity: 'warning', message: 'Deprecated attribute', file: 'main.tf', line: 7 },
  ],
};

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

const route = (url: string, method: string): Promise<Response> => {
  const marker = url.indexOf('/api/tofu/');
  if (marker >= 0) {
    const path = url.slice(marker);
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
    if (stage === 'fmt') return jsonResponse(200, FMT_FAIL_BODY);
    if (stage) return jsonResponse(200, { ...BASE_RESULT, stage, exit_code: 0, ok: true, duration_ms: 20 });
  }
  return jsonResponse(200, {});
};

const installFetch = () => {
  const impl = vi.fn((input: unknown, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : String(input);
    const method = (init?.method || 'GET').toUpperCase();
    return route(url, method);
  });
  vi.stubGlobal('fetch', impl);
};

// --- Runbar-seam helpers (the chips that used to drive stages are gone) -----

const onRunbar = vi.fn();
let stageNonce = 0;

const panelJsx = (runStageRequest?: { stageId: string; nonce: number }) => (
  <MonacoWorkspacePanel
    workspaceId={SID}
    files={[MAIN_TF]}
    selectedFile={MAIN_TF}
    onFileSelect={vi.fn()}
    onAddLog={vi.fn()}
    onRunbarStateChange={onRunbar}
    {...(runStageRequest ? { runStageRequest } : {})}
  />
);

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

// --- Suite ------------------------------------------------------------------

describe('MonacoWorkspacePanel — T10: no internal dock/ribbon; run-edge seams survive', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', TOKEN);
    toastMock.api.mockClear();
    markerMock.calls.length = 0;
    onRunbar.mockClear();
    stageNonce = 0;
    (globalThis as Record<string, unknown>).__dockEditorHarness = { mounted: false };
    (globalThis as Record<string, unknown>).__dockFakeEditor = buildFakeEditor();
    // The supplementary WS mirror must never dial out from jsdom; REST is truth.
    vi.stubGlobal('WebSocket', undefined);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
    delete (globalThis as Record<string, unknown>).__dockEditorHarness;
    delete (globalThis as Record<string, unknown>).__dockFakeEditor;
  });

  it('(a) the panel renders NO internal dock / ribbon / header / tree — editor stays', () => {
    installFetch();
    render(panelJsx());

    expect(screen.getByTestId('monaco-stub')).toBeInTheDocument();

    // The consolidated dock is gone: the shell renders its own dock since T9.
    expect(screen.queryAllByTestId(/^dock-pane-tab-/)).toHaveLength(0);
    expect(screen.queryByTestId('ide-bottom-dock')).toBeNull();
    // The ribbon (pipeline/plan/apply sections) is gone.
    expect(screen.queryByTestId('pipeline-ribbon')).toBeNull();
    expect(screen.queryByTestId('ribbon-section-pipeline')).toBeNull();
    // The header Problems badge is gone.
    expect(screen.queryByTestId('header-problems-badge')).toBeNull();
    // The internal file tree is gone.
    expect(screen.queryByTestId('file-tree-stub')).toBeNull();
  });

  it('(b) a failed stage fires exactly ONE failed-edge toast — no dock tab is stolen (there is no dock)', async () => {
    installFetch();
    const { rerender } = render(panelJsx());

    // Drive the format stage through the surviving runStageRequest seam; the
    // server refuses it (FMT_FAIL_BODY).
    await runStageViaSeam(rerender, 'format', 'failed');

    // Exactly ONE toast fires on the failed edge.
    await waitFor(() => {
      const failedToasts = toastMock.api.mock.calls.filter((args) =>
        String((args as unknown[])[0]).includes('failed')
      );
      expect(failedToasts).toHaveLength(1);
    });

    // The Runbar seam carries the failure (replaces the retired data-pulse
    // counter): the emitted state shows format failed.
    const last = onRunbar.mock.calls.at(-1)?.[0] as RunbarState;
    expect(last.stageStates.format?.status).toBe('failed');
  });

  it('(c) failing diagnostics still feed the editor marker pipeline (setModelMarkers)', async () => {
    installFetch();
    const { rerender } = render(panelJsx());

    await runStageViaSeam(rerender, 'format', 'failed');

    // The failed fmt diagnostics reach the KEEP-listed marker seam.
    await waitFor(() => {
      const painted = markerMock.calls.flatMap(([, , markers]) => markers as Array<{ message?: string }>);
      expect(
        painted.some((marker) => String(marker.message ?? '').includes('aws_subnet.id'))
      ).toBe(true);
    });
  });
});
