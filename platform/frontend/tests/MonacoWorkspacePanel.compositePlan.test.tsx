// SPDX-License-Identifier: MPL-2.0
/**
 * Card P2.2 \u2014 combined review drawer for COMPOSITE sessions (extends the
 * MonacoWorkspacePanel.tofuFlow mock harness: real panel + real
 * tofuPlanService against a mocked global.fetch).
 *
 *   1. Composite envelope \u2192 drawer shows the infra table AND the
 *      ConfigPreviewPanel + combined-review strip; approve is a SINGLE POST to
 *      /plan/approve stamped through ONE "Confirm & approve" click.
 *   2. Composite 409 `{error_code:"CONFIG_PREVIEW_REQUIRED", reason}` \u2192 the
 *      server reason surfaces in the toast + session notice (not raw JSON).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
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

/** T5: plan-approval buttons live inside the ribbon's Plan section — expand
 *  the ribbon and activate that section so role queries can reach them. */
const openRibbonPlanSection = () => {
  fireEvent.click(screen.getByTestId('ribbon-toggle'));
  fireEvent.click(screen.getByTestId('ribbon-section-plan'));
};

beforeEach(() => {
  localStorage.setItem('iacgenie_token', TOKEN);
  toastMock.success.mockClear();
  toastMock.error.mockClear();
  vi.stubGlobal('WebSocket', undefined);
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('MonacoWorkspacePanel \u2014 composite combined review (P2.2)', () => {
  it('shows the infra table AND the ConfigPreviewPanel under a combined-review strip', async () => {
    installFetch();
    renderPanel();

    // Drawer auto-opens once the composite plan loads.
    await waitFor(() => expect(screen.getByTestId('combined-review-strip')).toBeInTheDocument(), { timeout: 4000 });
    expect(screen.getByTestId('combined-review-strip').textContent).toContain(
      'infrastructure plan + configuration dry-run'
    );
    // Infra half: TofuPlanOutput renders its resource rows.
    expect(screen.getByText('aws_instance.web')).toBeInTheDocument();
    // CM half: the dry-run panel with the relabelled SIMULATED watermark.
    expect(screen.getByTestId('config-preview-panel')).toBeInTheDocument();
    expect(screen.getByTestId('config-preview-pass')).toBeInTheDocument();
  });

  it('approves BOTH halves with exactly ONE POST to /plan/approve', async () => {
    const calls = installFetch();
    renderPanel();

    openRibbonPlanSection();
    await waitFor(() => expect(screen.getByRole('button', { name: /Approve plan/i })).toBeInTheDocument(), { timeout: 4000 });
    fireEvent.click(screen.getByRole('button', { name: /Approve plan/i }));

    // Composite confirm copy mentions both halves.
    await waitFor(() =>
      expect(screen.getByText(/infrastructure plan AND the configuration dry-run/i)).toBeInTheDocument()
    );
    fireEvent.click(screen.getByRole('button', { name: /Confirm & approve/i }));

    await waitFor(() => expect(toastMock.success).toHaveBeenCalled(), { timeout: 4000 });
    const approveCalls = calls.filter(
      (call) => call.url.includes('/api/tofu/') && call.url.endsWith('/plan/approve') && call.method === 'POST'
    );
    expect(approveCalls).toHaveLength(1);
  });

  it('surfaces the CONFIG_PREVIEW_REQUIRED reason (toast + notice) on a composite 409', async () => {
    installFetch({ approveStatus: 409 });
    renderPanel();

    openRibbonPlanSection();
    await waitFor(() => expect(screen.getByRole('button', { name: /Approve plan/i })).toBeInTheDocument(), { timeout: 4000 });
    fireEvent.click(screen.getByRole('button', { name: /Approve plan/i }));
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /Confirm & approve/i })).toBeInTheDocument()
    );
    fireEvent.click(screen.getByRole('button', { name: /Confirm & approve/i }));

    await waitFor(() => expect(toastMock.error).toHaveBeenCalled(), { timeout: 4000 });
    const toasted = toastMock.error.mock.calls.map((args) => String(args[0])).join('\n');
    expect(toasted).toContain("preview status 'no_playbook'");
    // No raw JSON degradation anywhere in the user-facing copy.
    expect(toasted).not.toContain('"error_code"');
    // The session notice banner carries the same server reason.
    await waitFor(() =>
      expect(document.body.textContent || '').toContain("preview status 'no_playbook'")
    );
  });
});
