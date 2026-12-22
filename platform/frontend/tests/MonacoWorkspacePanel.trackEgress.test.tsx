// SPDX-License-Identifier: MPL-2.0
/**
 * T2 — Panel egress + tool-qualified run seam (NEW file; every existing
 * MonacoWorkspacePanel.*.test.tsx stays untouched).
 *
 * Proves (and only this file):
 *   (a) emitted RunbarState carries `tracks` with correct per-tool statuses
 *       (keyed by ToolId then stage id) — including a live status transition
 *       driven through the qualified run seam;
 *   (b) {stageId:'validate', tool:'puppet'} routes to the puppet track
 *       (POST /api/tofu/{sid}/cm/validate) while {stageId:'validate'} with no
 *       tool keeps the legacy first-match behavior (opentofu track wins the
 *       shared id — evidenced by the tofu eligibility refusal log and the
 *       ABSENCE of any CM POST);
 *   (c) a requiresApproval stage reached via a tool-qualified request opens
 *       the CM confirm-modal path WITHOUT firing the stage POST (state
 *       assertion, not DOM click-through).
 *
 * Harness cribbed from tests/MonacoWorkspacePanel.runbarState.test.tsx:
 * REAL MonacoWorkspacePanel against stubbed Monaco/toast/fake fetch router.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, waitFor } from '@testing-library/react';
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

const SID = 't2-track-egress-job';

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
  const impl = vi.fn((input: unknown, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : String(input);
    // CM stage transport (useCmStages): POST /api/tofu/{sid}/cm/{stage}.
    if (url.includes(`/api/tofu/${SID}/cm/`) && init?.method === 'POST') {
      return jsonResponse(200, { ok: true, exit_code: 0, duration_ms: 7, stdout: 'ok\n' });
    }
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
  return impl;
};

const cmPostCalls = (fetchImpl: ReturnType<typeof installFetch>, stage: string) =>
  fetchImpl.mock.calls.filter(
    ([input, init]) =>
      String(input).includes(`/api/tofu/${SID}/cm/${stage}`) &&
      (init as RequestInit | undefined)?.method === 'POST'
  );

// --- Suite ------------------------------------------------------------------

describe('MonacoWorkspacePanel — T2 track egress + tool-qualified run seam', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test.jwt.token');
    installFetch();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  // -- (a) tracks egress ------------------------------------------------------

  it('(a) emits tracks keyed by ToolId with honest per-stage entries', async () => {
    const onRunbarStateChange = vi.fn();
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        cmTool="puppet"
        onRunbarStateChange={onRunbarStateChange}
      />
    );

    await vi.waitFor(() => {
      expect(onRunbarStateChange).toHaveBeenCalled();
    });

    const state = onRunbarStateChange.mock.calls.at(-1)?.[0] as RunbarState;
    expect(state.tracks).toBeDefined();

    // Infra track always present + the elected CM track projected alongside.
    expect(Object.keys(state.tracks!).sort()).toEqual(['opentofu', 'puppet']);

    for (const id of ['format', 'init', 'validate', 'security', 'plan', 'apply']) {
      expect(state.tracks!.opentofu[id]).toBeDefined();
      expect(typeof state.tracks!.opentofu[id].status).toBe('string');
      expect(typeof state.tracks!.opentofu[id].running).toBe('boolean');
    }
    for (const id of ['validate', 'plan', 'apply']) {
      expect(state.tracks!.puppet[id]).toBeDefined();
      expect(typeof state.tracks!.puppet[id].status).toBe('string');
    }
    // Idle at mount — nothing has run yet.
    expect(state.tracks!.puppet.validate.status).toBe('idle');
    expect(state.tracks!.puppet.validate.running).toBe(false);
    // Legacy shared-id projection is untouched alongside the new field.
    expect(state.stageStates['validate']).toBeDefined();
  });

  it('(a) tracks reflect live per-tool status transitions', async () => {
    const onRunbarStateChange = vi.fn();
    const { rerender } = render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        cmTool="puppet"
        onRunbarStateChange={onRunbarStateChange}
        runStageRequest={{ stageId: 'validate', tool: 'puppet', nonce: 1 }}
      />
    );

    // The puppet `validate` stage settles through the real CM transport.
    await vi.waitFor(() => {
      const last = onRunbarStateChange.mock.calls.at(-1)?.[0] as RunbarState;
      expect(last.tracks?.puppet.validate.status).toBe('success');
      expect(last.tracks?.puppet.validate.running).toBe(false);
    });
    // Legacy first-match view still shows the OPENTOFU validate (unchanged).
    const last = onRunbarStateChange.mock.calls.at(-1)?.[0] as RunbarState;
    expect(last.stageStates['validate'].status).not.toBe('success');

    // Same nonce → no duplicate run.
    const postsBefore = cmPostCalls(
      (globalThis.fetch as unknown as ReturnType<typeof vi.fn>),
      'validate'
    ).length;
    rerender(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        cmTool="puppet"
        onRunbarStateChange={onRunbarStateChange}
        runStageRequest={{ stageId: 'validate', tool: 'puppet', nonce: 1 }}
      />
    );
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(
      cmPostCalls(globalThis.fetch as unknown as ReturnType<typeof vi.fn>, 'validate').length
    ).toBe(postsBefore);
  });

  // -- (b) tool-qualified routing vs legacy first-match ------------------------

  it('(b) {stageId:"validate", tool:"puppet"} routes to the puppet track', async () => {
    const fetchImpl = installFetch();
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        cmTool="puppet"
        runStageRequest={{ stageId: 'validate', tool: 'puppet', nonce: 1 }}
      />
    );

    // Puppet `validate` has no prerequisites → eligible immediately; the real
    // CM transport POSTs /api/tofu/{sid}/cm/validate.
    await waitFor(() => {
      expect(cmPostCalls(fetchImpl, 'validate')).toHaveLength(1);
    });
  });

  it('(b) {stageId:"validate"} without tool keeps legacy first-match (opentofu wins)', async () => {
    const fetchImpl = installFetch();
    const onAddLog = vi.fn();
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        cmTool="puppet"
        onAddLog={onAddLog}
        runStageRequest={{ stageId: 'validate', nonce: 1 }}
      />
    );

    // First-match picks the opentofu track; its validate is gated behind init,
    // so the honest refusal log names the TOFU backend stage — never the CM one.
    await waitFor(() => {
      expect(onAddLog).toHaveBeenCalledWith(
        expect.objectContaining({
          stage: 'tofu_validate',
          message: 'Requires Init to succeed first',
        })
      );
    });
    // And the puppet track was NOT touched.
    expect(cmPostCalls(fetchImpl, 'validate')).toHaveLength(0);
  });

  it('(b) unknown tool falls back to legacy first-match order', async () => {
    const fetchImpl = installFetch();
    const onAddLog = vi.fn();
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        cmTool="puppet"
        onAddLog={onAddLog}
        runStageRequest={{ stageId: 'validate', tool: 'ansible', nonce: 1 }}
      />
    );

    // 'ansible' does not own `validate`; ordering degrades to legacy first-match
    // → the opentofu gate refusal fires instead of any CM POST.
    await waitFor(() => {
      expect(onAddLog).toHaveBeenCalledWith(
        expect.objectContaining({ stage: 'tofu_validate' })
      );
    });
    expect(cmPostCalls(fetchImpl, 'validate')).toHaveLength(0);
  });

  it('(b) unknown stage id → honest no-op log, no execution', async () => {
    const fetchImpl = installFetch();
    const onAddLog = vi.fn();
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        cmTool="puppet"
        onAddLog={onAddLog}
        runStageRequest={{ stageId: 'no-such-stage', nonce: 1 }}
      />
    );

    await waitFor(() => {
      expect(onAddLog).toHaveBeenCalledWith(
        expect.objectContaining({
          stage: 'run_stage_request',
          status: 'error',
          message: expect.stringContaining('Unknown stage "no-such-stage"'),
        })
      );
    });
    const stagePosts = fetchImpl.mock.calls.filter(
      ([, init]) => (init as RequestInit | undefined)?.method === 'POST'
    );
    expect(stagePosts).toHaveLength(0);
  });

  // -- (c) requiresApproval via qualified request ------------------------------

  it('(c) qualified requiresApproval request opens the CM confirm gate before executing', async () => {
    const fetchImpl = installFetch();
    const { container } = render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={vi.fn()}
        cmTool="puppet"
        runStageRequest={{ stageId: 'apply', tool: 'puppet', nonce: 1 }}
      />
    );

    // State assertion (no click-through): the puppet confirm modal is OPEN and
    // named for the qualified target — the same gate the discrete chips use.
    await waitFor(() => {
      const modal = document.body.querySelector('[data-testid="cm-apply-confirm-modal"]');
      expect(modal).not.toBeNull();
      expect(modal!.textContent).toContain('Confirm puppet apply');
    });

    // The gate blocks execution until the operator confirms — no stage POST.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(cmPostCalls(fetchImpl, 'apply')).toHaveLength(0);
    expect(container.querySelector('[data-testid="monaco-stub"]')).not.toBeNull();
  });
});
