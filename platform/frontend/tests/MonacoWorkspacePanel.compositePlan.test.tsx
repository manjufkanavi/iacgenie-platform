// SPDX-License-Identifier: MPL-2.0
/**
 * Card P2.2 -> T10 REALIGNED - combined review for COMPOSITE sessions.
 *
 * T10 note: the composite review UI (combined-review strip, infra table,
 * ConfigPreviewPanel, approve controls) lived inside the panel's INTERNAL
 * PipelineRibbon Plan section - deleted chrome; the host shell now renders
 * plan/review surfaces. What remains of the panel's side of this contract,
 * and what this file now proves against the mocked global.fetch:
 *   1. the panel renders NO internal chrome at all (no ribbon / review strip /
 *      dock / tree) while the editor keeps rendering;
 *   2. the plan plumbing survives: driving the chain through the runStageRequest
 *      seam re-reads GET /plan when the Plan stage succeeds (server truth stays
 *      authoritative), and the Runbar seam (onRunbarStateChange) tracks every
 *      stage verdict end-to-end.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { RunbarState } from '../ui/MonacoWorkspacePanel';
import type { GeneratedFile } from '../types';

// --- Module mocks (same factories as the tofuFlow suite) -------------------

const toastMock = vi.hoisted(() => {
  const success = vi.fn((_message?: string) => '');
  const error = vi.fn((_message?: string) => '');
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

const SID = 'p22-composite-job';
const TOKEN = 'test.jwt.token';
const PLAN_SHA = '9f2c1ab7de4405ce8b1d0a3f6c7e5129b8aa4d0f36cc7be12905fd8a74c63e10';
const PREVIEW_SHA = 'aa' + '1'.repeat(62);

const MAIN_TF: GeneratedFile = {
  name: 'main.tf',
  language: 'hcl',
  content: 'resource "null_resource" "one" {}\n',
};

const PLAN_DOCUMENT = {
  format_version: '1.2',
  terraform_version: '1.12.5',
  timestamp: '2026-12-08T16:02:58Z',
  planned_add: 1,
  planned_change: 0,
  planned_destroy: 0,
  resource_summary: { add: 1, change: 0, destroy: 0, no_op: 0, read: 0, total: 1 },
  resources_truncated: false,
  output_changes: 0,
  resources: [
    {
      address: 'aws_instance.web',
      type: 'aws_instance',
      name: 'web',
      provider_name: 'registry.opentofu.org/hashicorp/aws',
      mode: 'managed',
      actions: ['create'],
      category: 'add',
      attributes: { added: ['ami'], removed: [], updated: [], unchanged: 0 },
    },
  ],
};

const SUCCESS_PREVIEW = {
  session_id: SID,
  tool: 'ansible',
  mode: 'verify',
  argv: ['ansible-playbook', '--syntax-check', 'site.yml'],
  exit_code: 0,
  timed_out: false,
  ok: true,
  output_tail: 'playbook OK',
  targets: ['cfg-1'],
  profile: 'sim-native',
  node_topology: 'container-native',
  fidelity: 'SIMULATED',
  inputs_digest: 'digest-1',
  generated_at: '2026-12-08T16:04:11Z',
  sha256: PREVIEW_SHA,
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
  security: {
    stage: 'security',
    verdict: 'pass',
    findings: [],
    severity_counts: {},
    meta: {},
    warnings: [],
    reasons: [],
    session_id: SID,
    blocking: false,
  },
  plan: {
    ...BASE_RESULT,
    stage: 'plan',
    exit_code: 0,
    ok: true,
    duration_ms: 121,
    artifacts: { tfplan: `/workspace/sandboxes/${SID}/terraform.tfplan` },
  },
  apply: { ...BASE_RESULT, stage: 'apply', exit_code: 0, ok: true, duration_ms: 900 },
};

interface ScenarioState { approved: boolean; }

interface ScenarioOverrides {
  /** Force POST /plan/approve to this status; 409 exercises the composite gate. */
  approveStatus?: number;
}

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

const statusBody = () => ({
  session_id: SID,
  workspace_exists: true,
  file_count: 1,
  files: ['main.tf'],
  runs: [],
  snapshots: [],
  last_stage: null,
  runner: { workspace_root: '/workspace/sandboxes', max_concurrency: 4 },
});

const compositePlanBody = (state: ScenarioState) => ({
  session_id: SID,
  review_mode: 'composite',
  infra_plan: {
    plan: PLAN_DOCUMENT,
    resource_summary: PLAN_DOCUMENT.resource_summary,
    plan_sha256: PLAN_SHA,
    approved: state.approved,
    approval: state.approved
      ? { approved_by: 'tester', approved_at: '2026-12-08T16:04:11Z', comment: null }
      : null,
    artifacts: { plan_minio_key: null, tfplan_minio_key: null },
  },
  config_preview: SUCCESS_PREVIEW,
  // Both-halves bool: infra half may be stamped while the preview stamp lags.
  approved: false,
  artifacts: { plan_minio_key: null, tfplan_minio_key: null },
});

const route = (
  url: string,
  method: string,
  state: ScenarioState,
  ov: ScenarioOverrides
): Promise<Response> => {
  const marker = url.indexOf('/api/tofu/');
  if (marker >= 0) {
    const path = url.slice(marker);

    if (method === 'GET' && path.endsWith('/status')) return jsonResponse(200, statusBody());
    if (method === 'GET' && path.endsWith('/plan')) return jsonResponse(200, compositePlanBody(state));

    if (method === 'POST' && path.endsWith('/plan/approve')) {
      if (ov.approveStatus === 409) {
        return jsonResponse(409, {
          detail: {
            error_code: 'CONFIG_PREVIEW_REQUIRED',
            message: 'Composite session: a fresh CM dry-run preview must be reviewed.',
            reason: "preview status 'no_playbook'",
            config_preview: { status: 'no_playbook', detail: 'none', sha256: null },
          },
        });
      }
      state.approved = true;
      return jsonResponse(200, {
        session_id: SID,
        approved: true,
        plan_sha256: PLAN_SHA,
        approval: { approved_by: 'tester', approved_at: '2026-12-08T16:04:11Z', comment: null },
        config_preview_sha256: PREVIEW_SHA,
        composite: true,
      });
    }

    if (/\/sim-[a-z-]+\/?$/.test(path)) return jsonResponse(404, { detail: 'not found' });

    const stage = /(fmt|init|validate|security|plan|apply)$/.exec(path)?.[1];
    if (stage) return jsonResponse(200, STAGE_RESULT[stage]);
  }
  return jsonResponse(200, {});
};

const installFetch = (overrides: ScenarioOverrides = {}) => {
  const state: ScenarioState = { approved: false };
  const calls: Array<{ url: string; method: string }> = [];
  const impl = vi.fn((input: unknown, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : String(input);
    const method = (init?.method || 'GET').toUpperCase();
    calls.push({ url, method });
    return route(url, method, state, overrides);
  });
  vi.stubGlobal('fetch', impl);
  return calls;
};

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

const runChainUpTo = async (rerender: (ui: React.ReactElement) => void, stop: string) => {
  const order = ['format', 'init', 'validate', 'security', 'plan', 'apply'];
  for (const stage of order.slice(0, order.indexOf(stop) + 1)) {
    await runStageViaSeam(rerender, stage);
  }
};

beforeEach(() => {
  localStorage.setItem('iacgenie_token', TOKEN);
  toastMock.success.mockClear();
  toastMock.error.mockClear();
  onRunbar.mockClear();
  stageNonce = 0;
  vi.stubGlobal('WebSocket', undefined);
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('MonacoWorkspacePanel - composite session after T10 chrome removal', () => {
  it('(a) renders NO internal chrome (no ribbon / review strip / dock / tree) - editor stays', () => {
    installFetch();
    render(panelJsx());

    expect(screen.getByTestId('monaco-stub')).toBeInTheDocument();
    // Every piece of the former composite-review home is gone.
    expect(screen.queryByTestId('pipeline-ribbon')).toBeNull();
    expect(screen.queryByTestId('ribbon-section-plan')).toBeNull();
    expect(screen.queryByTestId('combined-review-strip')).toBeNull();
    expect(screen.queryByTestId('config-preview-panel')).toBeNull();
    expect(screen.queryAllByTestId(/^dock-pane-tab-/)).toHaveLength(0);
    expect(screen.queryByTestId('file-tree-stub')).toBeNull();
    expect(screen.queryByTestId('header-problems-badge')).toBeNull();
  });

  it('(b) the plan-seam survives: Plan-stage success re-reads GET /plan and the Runbar seam tracks every verdict', async () => {
    const calls = installFetch();
    const { rerender } = render(panelJsx());

    // Mount already read the composite plan once.
    await waitFor(() =>
      expect(calls.filter((c) => c.url.includes('/api/tofu/') && c.url.endsWith('/plan') && c.method === 'GET').length)
        .toBeGreaterThanOrEqual(1)
    );

    await runChainUpTo(rerender, 'plan');

    // Exactly one POST /plan ...
    const planPosts = calls.filter(
      (c) => c.url.includes('/api/tofu/') && c.url.endsWith('/plan') && c.method === 'POST'
    );
    expect(planPosts).toHaveLength(1);

    // ... and the fresh plan flips the server-truth re-read (the document
    // itself is now rendered by the SHELL, not the panel).
    await waitFor(() =>
      expect(calls.filter((c) => c.url.includes('/api/tofu/') && c.url.endsWith('/plan') && c.method === 'GET').length)
        .toBeGreaterThanOrEqual(2)
    );

    // The Runbar seam tracked every stage verdict of the chain.
    const last = onRunbar.mock.calls.at(-1)?.[0] as RunbarState;
    for (const id of ['format', 'init', 'validate', 'security', 'plan']) {
      expect(last.stageStates[id]?.status).toBe('success');
    }

    // Every tofu call is addressed to OUR workspace session - no stray ids.
    const tofuUrls = calls.filter((call) => call.url.includes('/api/tofu/')).map((call) => call.url);
    expect(tofuUrls.length).toBeGreaterThan(0);
    for (const url of tofuUrls) expect(url).toContain(`/api/tofu/${SID}/`);
  });
});
