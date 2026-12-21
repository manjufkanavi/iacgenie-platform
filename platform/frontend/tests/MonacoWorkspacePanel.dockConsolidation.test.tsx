// SPDX-License-Identifier: MPL-2.0
/**
 * T5 — dock consolidation + kill pane auto-switch + PipelineRibbon.
 *
 * What this file proves (and only this file):
 *   (a) the bottom dock carries EXACTLY two panes — Logs + Problems;
 *   (b) the old pipeline/plan/apply dock tabs are gone (they live in the
 *       PipelineRibbon now);
 *   (c) a failing stage NEVER steals the active dock tab (auto-switch is dead):
 *       Logs stays aria-pressed, the failed edge fires exactly one toast and
 *       the ribbon's data-pulse counter increments;
 *   (d) the header Problems badge opens the dock's Problems tab.
 *
 * Harness cribbed from tests/MonacoWorkspacePanel.stageFix.test.tsx: REAL
 * MonacoWorkspacePanel + REAL useStageRuns against a fake fetch router.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { GeneratedFile } from '../types';

// --- Module mocks (same factories as the other panel suites) ----------------

const toastMock = vi.hoisted(() => {
  const success = vi.fn(() => '');
  const error = vi.fn(() => '');
  const loading = vi.fn(() => '');
  const dismiss = vi.fn();
  // T5: the panel's ribbon effect calls bare toast(msg, {icon}) on run edges,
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

vi.mock('monaco-editor', () => ({
  __esModule: true,
  languages: {
    getLanguages: () => [],
    register: () => undefined,
    setMonarchTokensProvider: () => undefined,
    setLanguageConfiguration: () => undefined,
  },
  editor: {
    defineTheme: () => undefined,
    setModelMarkers: () => undefined,
    getModel: () => null,
    getModels: () => [],
    createModel: () => null,
    setColorTheme: () => undefined,
  },
}));

vi.mock('@monaco-editor/react', async () => {
  const { createElement } = await import('react');
  const MonacoStub = () => createElement('div', { 'data-testid': 'monaco-stub' });
  return { __esModule: true, default: MonacoStub, DiffEditor: MonacoStub, loader: { config: vi.fn() } };
});

vi.mock('@/FileTree', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: ({ files }: { files: Array<{ name: string }> }) =>
      createElement(
        'div',
        { 'data-testid': 'file-tree-stub' },
        files.map((file) => createElement('span', { key: file.name }, file.name))
      ),
  };
});

vi.mock('@/workflowService', () => {
  const getFileContent = vi.fn(async () => '');
  return { __esModule: true, workflowService: { getFileContent }, default: { getFileContent } };
});

// --- Fixtures ---------------------------------------------------------------

const SID = 'dock-t5-job';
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
  // T9(e): diagnostics feed the Problems pane so the segmented badges light up.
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

const renderPanel = () =>
  render(
    <MonacoWorkspacePanel
      workspaceId={SID}
      files={[MAIN_TF]}
      selectedFile={MAIN_TF}
      onFileSelect={vi.fn()}
      onAddLog={vi.fn()}
    />
  );

// --- Stage-rail helpers (copied from the tofuFlow suite) --------------------

const chipNode = (label: string): HTMLElement | null => {
  for (const element of screen.queryAllByText(label)) {
    const parent = element.parentElement;
    if (parent && parent.classList.contains('cursor-pointer')) return parent;
  }
  return null;
};

const chipShowsColour = (label: string, fragment: string): boolean => {
  const node = chipNode(label);
  return node ? node.querySelector(`[class*="${fragment}"]`) !== null : false;
};

const chipIsBlocked = (label: string): boolean =>
  chipNode(label)?.classList.contains('cursor-not-allowed') ?? true;

// --- Suite ------------------------------------------------------------------

describe('MonacoWorkspacePanel — T5 dock consolidation + pipeline ribbon', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', TOKEN);
    toastMock.api.mockClear();
    // The supplementary WS mirror must never dial out from jsdom; REST is truth.
    vi.stubGlobal('WebSocket', undefined);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('(a)+(b) the dock carries exactly Logs + Problems — pipeline/plan/apply moved to the ribbon', () => {
    installFetch();
    renderPanel();

    const tabs = screen.queryAllByTestId(/^dock-pane-tab-/);
    expect(tabs).toHaveLength(2);
    const ids = tabs.map((tab) => tab.getAttribute('data-testid'));
    expect(ids).toContain('dock-pane-tab-logs');
    expect(ids).toContain('dock-pane-tab-problems');

    // The retired tabs are gone for good.
    expect(screen.queryByTestId('dock-pane-tab-pipeline')).toBeNull();
    expect(screen.queryByTestId('dock-pane-tab-plan')).toBeNull();
    expect(screen.queryByTestId('dock-pane-tab-apply')).toBeNull();

    // And their homes exist in the ribbon instead.
    expect(screen.getByTestId('pipeline-ribbon')).toBeInTheDocument();
    expect(screen.getByTestId('ribbon-section-pipeline')).toBeInTheDocument();
    expect(screen.getByTestId('ribbon-section-plan')).toBeInTheDocument();
    expect(screen.getByTestId('ribbon-section-apply')).toBeInTheDocument();
  });

  it('(c) a failed stage never steals the dock tab — one toast on the failed edge, data-pulse increments', async () => {
    installFetch();
    renderPanel();

    // Ribbon starts un-pulsed.
    expect(screen.getByTestId('pipeline-ribbon').getAttribute('data-pulse')).toBe('0');

    // Rail is interactive once the session + bearer token are visible to the hook.
    await waitFor(() => expect(chipIsBlocked('Format')).toBe(false), { timeout: 4000 });
    const node = chipNode('Format');
    expect(node).not.toBeNull();
    fireEvent.click(node!);

    // The chip went red = the stage failed server-side.
    await waitFor(() => expect(chipShowsColour('Format', 'red')).toBe(true), { timeout: 4000 });

    // The dead auto-switch: Logs REMAINS the active dock pane.
    expect(screen.getByTestId('dock-pane-tab-logs').getAttribute('aria-pressed')).toBe('true');

    // Exactly ONE toast fires on the failed edge.
    await waitFor(() => {
      const failedToasts = toastMock.api.mock.calls.filter((args) =>
        String((args as unknown[])[0]).includes('failed')
      );
      expect(failedToasts).toHaveLength(1);
    });

    // The ribbon pulses instead of the dock switching.
    await waitFor(() =>
      expect(Number(screen.getByTestId('pipeline-ribbon').getAttribute('data-pulse'))).toBeGreaterThan(0)
    );
  });

  it('(d) the header Problems badge opens the dock Problems tab', () => {
    installFetch();
    renderPanel();

    expect(screen.getByTestId('dock-pane-tab-problems').getAttribute('aria-pressed')).toBe('false');
    fireEvent.click(screen.getByTestId('header-problems-badge'));
    expect(screen.getByTestId('dock-pane-tab-problems').getAttribute('aria-pressed')).toBe('true');
  });

  it('(e) the problems tab badge is segmented', async () => {
    installFetch();
    renderPanel();

    await waitFor(() => expect(chipIsBlocked('Format')).toBe(false), { timeout: 4000 });
    fireEvent.click(chipNode('Format')!);

    const tab = await waitFor(() => {
      const node = within(screen.getByTestId('dock-pane-tab-problems')).queryByTestId('problems-segmented-badge');
      expect(node).not.toBeNull();
      return node!;
    }, { timeout: 4000 });
    expect(within(tab).getByText('1')).toHaveClass('text-red-500');      // errors
    expect(within(tab).getByText('/1')).toHaveClass('text-amber-500');   // warnings
    expect(within(screen.getByTestId('header-problems-badge')).getByTestId('problems-segmented-badge')).toBeInTheDocument();
  });
});
