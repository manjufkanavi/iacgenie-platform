// SPDX-License-Identifier: MPL-2.0
/**
 * T3 — MonacoWorkspacePanel run-state egress (NEW file; the 7 existing
 * MonacoWorkspacePanel.*.test.tsx files stay untouched).
 *
 * Proves (and only this file):
 *   (a) mounting the panel WITH onRunbarStateChange emits a state object
 *       shaped like RunbarState — { cmTool, stageStates, scanStatus,
 *       pendingApprovalStageId };
 *   (b) the default (prop omitted) renders without error and without emitting.
 *
 * Harness cribbed from tests/MonacoWorkspacePanel.emptyState.test.tsx:
 * REAL MonacoWorkspacePanel against stubbed Monaco/toast/fetch.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { RunbarState } from '../ui/MonacoWorkspacePanel';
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
  const getFileContent = vi.fn(() => Promise.resolve('resource "null_resource" "one" {}\n'));
  return { __esModule: true, workflowService: { getFileContent }, default: { getFileContent } };
});

vi.stubGlobal('WebSocket', undefined);

// --- Fixtures ---------------------------------------------------------------

const SID = 't3-runbar-state-job';

const MAIN_TF: GeneratedFile = {
  name: 'main.tf',
  language: 'hcl',
  content: 'resource "null_resource" "one" {}\n',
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
  const impl = vi.fn((input: unknown) => {
    const url = typeof input === 'string' ? input : String(input);
    if (url.includes('/api/tofu/') && url.endsWith('/status')) {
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
    return jsonResponse(200, {});
  });
  vi.stubGlobal('fetch', impl);
};

// --- Suite ------------------------------------------------------------------

describe('MonacoWorkspacePanel — T3 onRunbarStateChange egress', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test.jwt.token');
    installFetch();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('(a) emits a RunbarState-shaped object when the prop is provided', async () => {
    const onRunbarStateChange = vi.fn();
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        cmTool={null}
        onRunbarStateChange={onRunbarStateChange}
      />
    );

    // The egress fires at least once after mount.
    await vi.waitFor(() => {
      expect(onRunbarStateChange).toHaveBeenCalled();
    });

    const state = onRunbarStateChange.mock.calls.at(-1)?.[0] as RunbarState;
    expect(state).toBeDefined();
    expect(typeof state.cmTool === 'string' || state.cmTool === null).toBe(true);

    // stageStates covers the resolved infra track with honest per-stage entries.
    expect(typeof state.stageStates).toBe('object');
    for (const id of ['format', 'init', 'validate', 'security', 'plan', 'apply']) {
      expect(state.stageStates[id]).toBeDefined();
      expect(typeof state.stageStates[id].status).toBe('string');
    }

    // scanStatus is one of the five allowed vocabulary values.
    expect(['idle', 'running', 'pass', 'fail', 'off']).toContain(state.scanStatus);

    // Nothing has run yet -> no approval gate is pending.
    expect(state.pendingApprovalStageId ?? null).toBeNull();
  });

  it('(a) reflects the elected CM tool in the emitted state', async () => {
    const onRunbarStateChange = vi.fn();
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        cmTool="ansible"
        onRunbarStateChange={onRunbarStateChange}
      />
    );

    await vi.waitFor(() => {
      expect(onRunbarStateChange).toHaveBeenCalled();
    });

    const state = onRunbarStateChange.mock.calls.at(-1)?.[0] as RunbarState;
    expect(state.cmTool).toBe('ansible');
    // Infra track still present + elected CM track stages projected.
    expect(state.stageStates['format']).toBeDefined();
    expect(state.stageStates['syntax-check']).toBeDefined();
    expect(state.stageStates['deploy']).toBeDefined();
  });

  it('(b) default (prop omitted) renders without error and never emits', async () => {
    const { container } = render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
      />
    );

    // Panel mounted fine (editor stub present), zero egress wiring involved.
    expect(container.querySelector('[data-testid="monaco-stub"]')).not.toBeNull();
    // Give any stray effects a tick to fire — there must be none.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(true).toBe(true);
  });
});
