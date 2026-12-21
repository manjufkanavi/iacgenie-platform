// SPDX-License-Identifier: MPL-2.0
/**
 * T7 — save-model overhaul coverage.
 *
 * Pins the new per-file save lifecycle in MonacoWorkspacePanel:
 *  (a) offline edits persist under `iacgenie_offline:<file>` (NOT the legacy
 *      `offline_backup` blob),
 *  (b) Cmd/Ctrl+S flushes IMMEDIATELY via exactly one POST /api/code/save,
 *  (c) a failing save surfaces the panel-level error banner whose Retry
 *      re-POSTs through the same flush path,
 *  (d) the editor shows a read-only lock chip while a pipeline stage runs and
 *      drops it when the stage completes,
 *  (e) DiffEditor's `original` prop is the SERVER BASELINE, not live content.
 *
 * Mock preamble copied from tests/MonacoWorkspacePanel.securityFix.test.tsx
 * (with the additions T7 requires: monaco KeyMod/KeyCode, an onMount-driving
 * editor stub and a controllable useStageRuns mock).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { GeneratedFile } from '../types';

// ---------------------------------------------------------------------------
// Module mocks (factories are hoisted above the imports they protect)
// ---------------------------------------------------------------------------

const toastMock = vi.hoisted(() => {
  const dismiss = vi.fn();
  const api = Object.assign(vi.fn(() => ''), {
    success: vi.fn(() => ''),
    error: vi.fn(() => ''),
    loading: vi.fn(() => ''),
    dismiss,
    custom: vi.fn(() => ''),
    remove: dismiss,
  });
  return { api };
});

vi.mock('react-hot-toast', () => ({ __esModule: true, default: toastMock.api }));

/** monaco-editor: namespaces touched at import/mount time + T7 keybinding constants. */
vi.mock('monaco-editor', () => ({
  __esModule: true,
  KeyMod: { CtrlCmd: 2048 },
  KeyCode: { KeyS: 49 },
  languages: {
    getLanguages: () => [],
    register: () => undefined,
    setMonarchTokensProvider: () => undefined,
    setLanguageConfiguration: () => undefined,
  },
  editor: {
    defineTheme: () => undefined,
    setModelMarkers: () => undefined,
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
}));

/** Fake standalone editor handed to onMount; tests drive it through globalThis. */
interface FakeEditor {
  value: string;
  fireChange: () => void;
}

vi.mock('@monaco-editor/react', async () => {
  const { createElement, useEffect } = await import('react');
  const MonacoStub = (props: any) => {
    useEffect(() => {
      // Capture whatever props the panel passed (needed for DiffEditor assertions).
      (globalThis as any).__lastMonacoProps = props;
      if (typeof props.onMount === 'function' && !(globalThis as any).__fakeEditor) {
        let value = (globalThis as any).__editorSeed ?? '';
        const changeListeners: Array<() => void> = [];
        const disposeListeners: Array<() => void> = [];
        const fake: FakeEditor = {
          get value() { return value; },
          set value(next: string) { value = next; },
          fireChange: () => changeListeners.forEach((cb) => cb()),
        } as unknown as FakeEditor & { value: string };
        const editorStub = {
          getValue: () => value,
          setValue: (next: string) => { value = next; },
          onDidChangeModelContent: (cb: () => void) => {
            changeListeners.push(cb);
            return { dispose: () => undefined };
          },
          addCommand: () => ({ dispose: () => undefined }),
          onDidDispose: (cb: () => void) => {
            disposeListeners.push(cb);
            return { dispose: () => undefined };
          },
          getModel: () => null,
        };
        (globalThis as any).__fakeEditor = fake;
        props.onMount(editorStub);
        // Mirror real Monaco teardown so window-level listeners never leak
        // across tests / editor swaps.
        return () => {
          disposeListeners.forEach((cb) => cb());
          if ((globalThis as any).__fakeEditor === fake) {
            (globalThis as any).__fakeEditor = null;
          }
        };
      }
    }, []);
    return createElement('div', { 'data-testid': 'monaco-stub' });
  };
  return { __esModule: true, default: MonacoStub, DiffEditor: MonacoStub, loader: { config: vi.fn() } };
});

/** Controllable stage-run state so test (d) can flip running -> done. */
const stageMock = vi.hoisted(() => ({
  setStatus: null as null | ((stageId: string, status: string) => void),
}));

vi.mock('../hooks/useStageRuns', async () => {
  const { STAGE_PIPELINES } = await import('../constants/stagePipelines');
  const { useState } = await import('react');
  return {
    __esModule: true,
    useStageRuns: () => {
      const [statuses, setStatuses] = useState<Record<string, string>>({});
      stageMock.setStatus = (stageId, status) =>
        setStatuses((prev) => ({ ...prev, [stageId]: status }));
      const anyRunning = Object.values(statuses).some((s) => s === 'running');
      const tracks: Record<string, any> = {
        opentofu: {
          stages: STAGE_PIPELINES.opentofu.map((def) => ({ id: def.id, status: statuses[def.id] ?? 'idle' })),
          eligibility: {},
          running: new Set<string>(),
          isExecuting: anyRunning,
          lastResults: {},
          diagnostics: {},
        },
      };
      const tofu = {
        stages: [],
        isExecuting: anyRunning,
        ready: true,
        wsMirrored: false,
        eligibility: {},
        runStage: async () => true,
        runAll: async () => true,
        cancel: () => undefined,
        refresh: async () => undefined,
        lastResults: {},
        diagnostics: [],
        repair: null,
        securityOutcome: null,
      };
      return { tracks, tofu, isExecuting: anyRunning, runStage: async () => true, runAll: async () => true, cancel: () => undefined };
    },
  };
});

// StageRunner renders against the mocked run state — stub it out of the way.
vi.mock('../ui/StageRunner', async () => {
  const { createElement } = await import('react');
  return { __esModule: true, default: () => createElement('div', { 'data-testid': 'stagerunner-stub' }) };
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

// ---------------------------------------------------------------------------
// Fixtures + transport
// ---------------------------------------------------------------------------

const SID = 'sess-t7';
const PROJECT_ID = 'proj-t7';

const BASELINE_CONTENT = 'resource "aws_s3_bucket" "b" {\n  acl = "private"\n}\n';

const MAIN_TF: GeneratedFile = {
  name: 'main.tf',
  language: 'hcl',
  content: BASELINE_CONTENT,
};

interface CallRecord { url: string; method: string; body?: any; }

const jsonResponse = (status: number, body: unknown): Promise<Response> => {
  const text = JSON.stringify(body);
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    headers: { get: () => null },
    json: () => Promise.resolve(body),
    text: () => Promise.resolve(text),
  }) as unknown as Promise<Response>;
};

interface ScenarioOptions {
  /** Response code for POST /api/code/save (default 200). */
  saveStatus?: () => number;
}

const installFetch = (opts: ScenarioOptions = {}): CallRecord[] => {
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
    if (method === 'POST' && url.includes('/api/code/save')) {
      return jsonResponse(opts.saveStatus ? opts.saveStatus() : 200, {});
    }
    return jsonResponse(200, {});
  });
  vi.stubGlobal('fetch', impl);
  return calls;
};

const callsTo = (calls: CallRecord[], needle: string, method?: string) =>
  calls.filter((call) => call.url.includes(needle) && (!method || call.method === method));

// ---------------------------------------------------------------------------
// Render helpers
// ---------------------------------------------------------------------------

const renderPanel = () =>
  render(
    <MonacoWorkspacePanel
      workspaceId={SID}
      projectId={PROJECT_ID}
      files={[MAIN_TF]}
      selectedFile={MAIN_TF}
      onFileSelect={vi.fn()}
      onAddLog={vi.fn()}
    />
  );

const fakeEditor = (): FakeEditor => (globalThis as any).__fakeEditor;

/** Simulate a user edit: update buffer value + fire the change listener. */
const editEditor = (content: string) => {
  const ed = fakeEditor();
  ed.value = content;
  ed.fireChange();
};

const pressCmdS = () => {
  fireEvent.keyDown(window, { key: 's', metaKey: true });
};

beforeEach(() => {
  localStorage.clear();
  (globalThis as any).__fakeEditor = null;
  (globalThis as any).__lastMonacoProps = null;
  (globalThis as any).__editorSeed = '';
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe('MonacoWorkspacePanel — T7 save model', () => {
  it('(a) offline edit writes iacgenie_offline:main.tf, NOT the legacy offline_backup blob', async () => {
    installFetch();
    renderPanel();

    fireEvent(window, new Event('offline'));
    editEditor('# edited while offline\n');

    // Debounced auto-save fires after 2s through the offline branch.
    await waitFor(
      () => expect(localStorage.getItem('iacgenie_offline:main.tf')).toBe('# edited while offline\n'),
      { timeout: 4500 }
    );
    expect(localStorage.getItem('iacgenie_offline_files')).toBeNull();
    expect(localStorage.getItem('iacgenie_offline:main.tf')).not.toContain('offline_backup');
  });

  it('(b) Cmd+S triggers an immediate POST /api/code/save exactly once', async () => {
    const calls = installFetch();
    renderPanel();

    editEditor('# explicit save\n');
    pressCmdS();

    await waitFor(() =>
      expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(1),
      { timeout: 3000 }
    );
    expect(callsTo(calls, '/api/code/save', 'POST')[0]!.body.filepath).toBe('main.tf');
    expect(callsTo(calls, '/api/code/save', 'POST')[0]!.body.content).toBe('# explicit save\n');

    // The pending 2s debounce must NOT double-fire after the explicit flush.
    await new Promise((resolve) => setTimeout(resolve, 2300));
    expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(1);
  });

  it('(c) save 500 -> error banner visible; Retry re-POSTs and clears the banner', async () => {
    let fail = true;
    const calls = installFetch({ saveStatus: () => (fail ? 500 : 200) });
    renderPanel();

    editEditor('# failing save\n');
    pressCmdS();

    const banner = await screen.findByTestId('save-error-banner');
    expect(banner.textContent).toContain('Auto-save failed for main.tf');
    expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(1);

    // Flip the backend healthy, then Retry through the SAME flush path.
    fail = false;
    fireEvent.click(screen.getByText('Retry'));
    await waitFor(() =>
      expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(2),
      { timeout: 3000 }
    );
    await waitFor(() => expect(screen.queryByTestId('save-error-banner')).toBeNull(), { timeout: 3000 });
  });

  it('(d) lock chip appears while a stage runs and disappears when it completes', async () => {
    installFetch();
    renderPanel();

    expect(screen.queryByTestId('editor-read-only-chip')).toBeNull();

    act(() => { stageMock.setStatus!('format', 'running'); });
    const chip = await screen.findByTestId('editor-read-only-chip');
    expect(chip.textContent).toContain('Read-only while Format runs');

    act(() => { stageMock.setStatus!('format', 'success'); });
    await waitFor(() => expect(screen.queryByTestId('editor-read-only-chip')).toBeNull());
  });

  it('(e) DiffEditor original prop equals the server baseline, not live content', async () => {
    installFetch();
    renderPanel();

    // Offline draft exists under the per-file key; connection returns.
    localStorage.setItem('iacgenie_offline:main.tf', '# LOCAL DRAFT');
    fireEvent(window, new Event('online'));

    // Live buffer diverges from both the baseline and the draft.
    editEditor('# LIVE TAMPERED CONTENT');

    fireEvent.click(screen.getByText('Review Diff'));

    await waitFor(() =>
      expect((globalThis as any).__lastMonacoProps?.modified).toBeDefined(),
      { timeout: 3000 }
    );
    const diffProps = (globalThis as any).__lastMonacoProps;
    // The server baseline (prop content captured at mount), never the live edit.
    expect(diffProps.original).toBe(BASELINE_CONTENT);
    expect(String(diffProps.original)).not.toContain('LIVE TAMPERED');
    expect(screen.getByTestId('diff-baseline-label').textContent).toBe('Changes since generation');
  });
});
