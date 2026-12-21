// SPDX-License-Identifier: MPL-2.0
/**
 * T8 — external-chrome mode + reveal/run-stage seams + line tinting.
 *
 * What this file proves (and only this file):
 *   (a) chrome='external' suppresses the panel's OWN header / PipelineRibbon /
 *       FileTree sidebar / inner BottomDock while the editor keeps rendering;
 *       the default ('internal') renders every piece of chrome as before;
 *   (b) revealTarget nonce changes reveal + focus the named model (and switch
 *       files first for cross-file targets);
 *   (c) runStageRequest nonce changes drive the panel's EXISTING stage-execution
 *       path (opentofu track → POST /api/tofu/{sid}/fmt for 'format');
 *   (d) line tinting consumes the SAME normalized feed (markerEligibleProblems +
 *       pickMarkerKey) via editor.createDecorationsCollection.
 *
 * Harness cribbed from tests/MonacoWorkspacePanel.emptyState.test.tsx:
 * REAL MonacoWorkspacePanel against stubbed Monaco/toast/fetch — with the ONE
 * difference that the <Editor> stub fires onMount with a controllable fake
 * editor instance so the seam effects are observable.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { GeneratedFile } from '../types';

// --- Module mocks (same factories as the other panel suites) ----------------

const toastMock = vi.hoisted(() => {
  const api = Object.assign(vi.fn(() => ''), {
    success: vi.fn(() => ''),
    error: vi.fn(() => ''),
    loading: vi.fn(() => ''),
    dismiss: vi.fn(),
    custom: vi.fn(() => ''),
    remove: vi.fn(),
  });
  return api;
});

vi.mock('react-hot-toast', () => ({ __esModule: true, default: toastMock }));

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
    setModelLanguage: () => undefined,
    getModel: () => null,
    getModels: () => [],
    createModel: () => null,
    setColorTheme: () => undefined,
  },
  // handleEditorDidMount binds Cmd/Ctrl+S with these — the stub below DOES
  // fire onMount, so the constants must exist.
  KeyMod: { CtrlCmd: 2048 },
  KeyCode: { KeyS: 46 },
}));

// The editor stub FIRES onMount with a harness-owned fake editor so the panel's
// mount-time marker/tinting paint and the T8 seams become observable.
vi.mock('@monaco-editor/react', async () => {
  const { createElement, useEffect } = await import('react');
  const MonacoStub = (props: { onMount?: (editor: unknown, monaco: unknown) => void }) => {
    useEffect(() => {
      const g = globalThis as Record<string, unknown>;
      const harness = g.__t8EditorHarness as { mounted: boolean } | undefined;
      if (harness && !harness.mounted) {
        harness.mounted = true;
        props.onMount?.(g.__t8FakeEditor, {});
      }
    }, []);
    return createElement('div', { 'data-testid': 'monaco-stub' });
  };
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
  const getFileContent = vi.fn(() => Promise.resolve(''));
  return { __esModule: true, workflowService: { getFileContent }, default: { getFileContent } };
});

vi.stubGlobal('WebSocket', undefined);

// --- Fake editor harness -----------------------------------------------------

interface FakeModel {
  getLineCount: () => number;
  getLineMaxColumn: () => number;
  getVersionId: () => number;
}

interface FakeEditor {
  getModel: () => FakeModel | null;
  getValue: () => string;
  addCommand: ReturnType<typeof vi.fn>;
  onDidChangeModelContent: ReturnType<typeof vi.fn>;
  onDidDispose: ReturnType<typeof vi.fn>;
  setPosition: ReturnType<typeof vi.fn>;
  revealLineInCenter: ReturnType<typeof vi.fn>;
  revealRangeInCenter: ReturnType<typeof vi.fn>;
  focus: ReturnType<typeof vi.fn>;
  createDecorationsCollection: ReturnType<typeof vi.fn>;
  __decorations: { set: ReturnType<typeof vi.fn>; clear: ReturnType<typeof vi.fn> };
}

const buildFakeEditor = (): FakeEditor => {
  const model: FakeModel = {
    getLineCount: () => 25,
    getLineMaxColumn: () => 120,
    getVersionId: () => 7,
  };
  const decorations = { set: vi.fn(() => [] as string[]), clear: vi.fn() };
  return {
    getModel: () => model,
    getValue: () => 'resource "null_resource" "one" {}\n',
    addCommand: vi.fn(),
    onDidChangeModelContent: vi.fn(() => ({ dispose: vi.fn() })),
    onDidDispose: vi.fn(),
    setPosition: vi.fn(),
    revealLineInCenter: vi.fn(),
    revealRangeInCenter: vi.fn(),
    focus: vi.fn(),
    createDecorationsCollection: vi.fn(() => decorations),
    __decorations: decorations,
  };
};

let fakeEditor: FakeEditor;

// --- Fixtures ----------------------------------------------------------------

const SID = 't8-external-chrome-job';

const MAIN_TF: GeneratedFile = {
  name: 'main.tf',
  language: 'hcl',
  content: 'resource "null_resource" "one" {}\n',
};

const VARS_TF: GeneratedFile = {
  name: 'vars.tf',
  language: 'hcl',
  content: 'variable "region" { default = "us-east-1" }\n',
};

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

const installFetch = () => {
  const impl = vi.fn((input: unknown, _init?: unknown) => {
    const url = typeof input === 'string' ? input : String(input);
    if (url.includes('/api/tofu/') && url.endsWith('/status')) {
      return jsonResponse(200, {
        session_id: SID,
        workspace_exists: true,
        file_count: 2,
        files: ['main.tf', 'vars.tf'],
        runs: [],
        snapshots: [],
        last_stage: null,
        runner: { workspace_root: '/workspace/sandboxes', max_concurrency: 4 },
      });
    }
    return jsonResponse(200, {});
  });
  vi.stubGlobal('fetch', impl);
  return impl;
};

// --- Suite --------------------------------------------------------------------

describe('MonacoWorkspacePanel — T8 external chrome + reveal/run seams + tinting', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test.jwt.token');
    installFetch();
    fakeEditor = buildFakeEditor();
    (globalThis as Record<string, unknown>).__t8EditorHarness = { mounted: false };
    (globalThis as Record<string, unknown>).__t8FakeEditor = fakeEditor;
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
    delete (globalThis as Record<string, unknown>).__t8EditorHarness;
    delete (globalThis as Record<string, unknown>).__t8FakeEditor;
  });

  // -- (a) chrome escape hatch -------------------------------------------------

  it("(a) chrome='external' hides header / ribbon / file tree / inner dock; editor stays", () => {
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF, VARS_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        chrome="external"
      />
    );

    // Editor column survives…
    expect(screen.getByTestId('monaco-stub')).toBeInTheDocument();
    // …while every piece of internal chrome is gone.
    expect(screen.queryByTestId('header-problems-badge')).not.toBeInTheDocument();
    expect(screen.queryByTestId('pipeline-ribbon')).not.toBeInTheDocument();
    expect(screen.queryByTestId('ribbon-deploy-item')).not.toBeInTheDocument();
    expect(screen.queryByTestId('file-tree-stub')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sidebar-icon-rail')).not.toBeInTheDocument();
    expect(screen.queryByTestId('ide-bottom-dock')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dock-pane-tab-logs')).not.toBeInTheDocument();
  });

  it("(a) default (no chrome prop) renders ALL internal chrome — behavior unchanged", () => {
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF, VARS_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
      />
    );

    expect(screen.getByTestId('monaco-stub')).toBeInTheDocument();
    expect(screen.getByTestId('header-problems-badge')).toBeInTheDocument();
    expect(screen.getByTestId('pipeline-ribbon')).toBeInTheDocument();
    expect(screen.getByTestId('file-tree-stub')).toBeInTheDocument();
    expect(screen.getByTestId('ide-bottom-dock')).toBeInTheDocument();
  });

  it("(a) chrome='internal' is identical to the default", () => {
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        chrome="internal"
      />
    );
    expect(screen.getByTestId('pipeline-ribbon')).toBeInTheDocument();
    expect(screen.getByTestId('ide-bottom-dock')).toBeInTheDocument();
    expect(screen.getByTestId('file-tree-stub')).toBeInTheDocument();
  });

  // -- (b) revealTarget seam ---------------------------------------------------

  it('(b) revealTarget nonce change reveals + focuses the named model', () => {
    const { rerender } = render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF, VARS_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        revealTarget={{ file: 'main.tf', line: 4, nonce: 1 }}
      />
    );

    expect(fakeEditor.revealRangeInCenter).toHaveBeenCalledWith({
      startLineNumber: 4,
      startColumn: 1,
      endLineNumber: 4,
      endColumn: 120,
    });
    expect(fakeEditor.focus).toHaveBeenCalled();
    const callsAfterFirst = fakeEditor.revealRangeInCenter.mock.calls.length;

    // Same nonce → effect must NOT re-fire.
    rerender(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF, VARS_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        revealTarget={{ file: 'main.tf', line: 4, nonce: 1 }}
      />
    );
    expect(fakeEditor.revealRangeInCenter).toHaveBeenCalledTimes(callsAfterFirst);

    // New nonce → reveals at the new line.
    rerender(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF, VARS_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        revealTarget={{ file: 'main.tf', line: 9, nonce: 2 }}
      />
    );
    expect(fakeEditor.revealRangeInCenter).toHaveBeenLastCalledWith({
      startLineNumber: 9,
      startColumn: 1,
      endLineNumber: 9,
      endColumn: 120,
    });
  });

  it('(b) cross-file revealTarget switches to the target file first', () => {
    const onFileSelect = vi.fn();
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF, VARS_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={onFileSelect}
        revealTarget={{ file: 'vars.tf', line: 2, nonce: 1 }}
      />
    );
    // Cross-file targets ride the pending-jump stash: ask the parent to select.
    expect(onFileSelect).toHaveBeenCalledWith(
      expect.objectContaining({ name: 'vars.tf' })
    );
    // No blind reveal on the WRONG buffer.
    expect(fakeEditor.revealRangeInCenter).not.toHaveBeenCalled();
  });

  // -- (c) runStageRequest seam --------------------------------------------------

  it('(c) runStageRequest nonce change drives the existing stage-execution path', async () => {
    const fetchImpl = installFetch();
    const { rerender } = render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        runStageRequest={{ stageId: 'format', nonce: 1 }}
      />
    );

    // The panel's real path: useStageRuns → useTofuStages.runStage →
    // POST /api/tofu/{sid}/fmt ('format' → backend 'fmt').
    await waitFor(() => {
      const posted = fetchImpl.mock.calls.some(
        ([input, init]) =>
          String(input).includes(`/api/tofu/${SID}/fmt`) &&
          (init as RequestInit | undefined)?.method === 'POST'
      );
      expect(posted).toBe(true);
    });
    const postsBefore = fetchImpl.mock.calls.filter(
      ([input, init]) =>
        String(input).includes(`/api/tofu/${SID}/fmt`) &&
        (init as RequestInit | undefined)?.method === 'POST'
    ).length;

    // Same nonce (fresh object identity) → guard prevents a duplicate run.
    rerender(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        runStageRequest={{ stageId: 'format', nonce: 1 }}
      />
    );
    await waitFor(() => expect(fetchImpl).toHaveBeenCalled());
    const postsAfter = fetchImpl.mock.calls.filter(
      ([input, init]) =>
        String(input).includes(`/api/tofu/${SID}/fmt`) &&
        (init as RequestInit | undefined)?.method === 'POST'
    ).length;
    expect(postsAfter).toBe(postsBefore);
  });

  it('(c) no runStageRequest prop → no stage POST ever fires', async () => {
    const fetchImpl = installFetch();
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
      />
    );
    await waitFor(() => expect(fetchImpl).toHaveBeenCalled());
    const stagePosts = fetchImpl.mock.calls.filter(
      ([, init]) => (init as RequestInit | undefined)?.method === 'POST'
    );
    expect(stagePosts).toHaveLength(0);
  });

  // -- (d) line tinting ----------------------------------------------------------

  it('(d) tints error/warning lines via createDecorationsCollection from the same feed', async () => {
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        validationIssues={[
          { severity: 'error', message: 'Undefined resource', line: 3, column: 1 },
          { severity: 'warning', message: 'Deprecated attribute', line: 7, column: 5 },
        ]}
      />
    );

    await waitFor(() => {
      expect(fakeEditor.createDecorationsCollection).toHaveBeenCalled();
    });
    expect(fakeEditor.__decorations.set).toHaveBeenCalled();

    const lastCall = fakeEditor.__decorations.set.mock.calls.at(-1)?.[0] as Array<{
      range: { startLineNumber: number };
      options: { isWholeLine?: boolean; className?: string };
    }>;
    expect(Array.isArray(lastCall)).toBe(true);

    const errDeco = lastCall.find((entry) => entry.range.startLineNumber === 3);
    const warnDeco = lastCall.find((entry) => entry.range.startLineNumber === 7);
    expect(errDeco).toBeDefined();
    expect(errDeco!.options.className).toBe('iacgenie-line-tint-error');
    expect(errDeco!.options.isWholeLine).toBe(true);
    expect(warnDeco).toBeDefined();
    expect(warnDeco!.options.className).toBe('iacgenie-line-tint-warning');
    // Info-severity problems never tint (only error/warning semantics exist).
    expect(
      lastCall.every((entry) => entry.options.className === 'iacgenie-line-tint-error' ||
        entry.options.className === 'iacgenie-line-tint-warning')
    ).toBe(true);
  });

  it('(d) file-scope problems are never tinted (same eligibility as markers)', async () => {
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        validationIssues={[{ severity: 'error', message: 'file-level', line: 5, column: 1 }]}
        cmAdvisories={[{
          tool: 'ansible',
          message: 'Task names should start with an uppercase letter',
          line: 12,
        }]}
      />
    );

    await waitFor(() => {
      expect(fakeEditor.__decorations.set).toHaveBeenCalled();
    });
    const lastCall = fakeEditor.__decorations.set.mock.calls.at(-1)?.[0] as Array<{
      range: { startLineNumber: number };
    }>;
    // The lint advisory is fileScope=true → listed in Problems, never tinted.
    expect(lastCall.some((entry) => entry.range.startLineNumber === 12)).toBe(false);
    // The genuine error still tints.
    expect(lastCall.some((entry) => entry.range.startLineNumber === 5)).toBe(true);
  });
});
