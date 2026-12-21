// SPDX-License-Identifier: MPL-2.0
/**
 * GT-3 PART 2/3 -> T10 REALIGNED - mocked-API integration for the workspace panel.
 *
 * T10 note: the stage chips / plan drawer / approve controls these scenarios
 * drove were INTERNAL chrome (PipelineRibbon + StageRunner) - deleted. Stages
 * are now driven through the surviving runStageRequest nonce seam and verdicts
 * are observed via onRunbarStateChange; the panel-level cues that survived the
 * chrome removal (session-notice banner, toasts, plan re-read, Floci confirm
 * modal) are what this file proves:
 *   1. happy path - fmt -> init -> validate -> security -> plan against the
 *      live session id; a successful Plan stage re-reads GET /plan (server
 *      truth); no alert banner on a healthy run.
 *   2. 403 - a forbidden stage produces a role="alert" banner phrased from the
 *      server detail, never a silent swallow; dismiss never retries.
 *   3. 404 on GET /plan stays BENIGN - no alarm.
 *   4. 409 on apply - the human gate's server reason surfaces (banner + toast)
 *      and the plan re-reads.
 *   5. unit - classifyTofuHttpFailure envelope parsing.
 *
 * Mocked: monaco (jsdom-hostile), the Monaco React wrappers, FileTree,
 * workflowService and react-hot-toast (spied). Deliberately NOT mocked:
 * tofuPlanService, useTofuStages - they are the subjects under test.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { RunbarState } from '../ui/MonacoWorkspacePanel';
import { classifyTofuHttpFailure } from '../hooks/useTofuStages';
import type { GeneratedFile } from '../types';

// ---------------------------------------------------------------------------
// Module mocks (factories are hoisted above the imports they protect)
// ---------------------------------------------------------------------------

/** react-hot-toast spies: the panel's toasts are assertions, not decoration. */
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

/** monaco-editor: only the handful of namespaces touched at import/mount time. */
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

/** @monaco-editor/react: placeholder editors + a no-op loader.config(). */
vi.mock('@monaco-editor/react', async () => {
  const { createElement } = await import('react');
  const MonacoStub = () => createElement('div', { 'data-testid': 'monaco-stub' });
  return { __esModule: true, default: MonacoStub, DiffEditor: MonacoStub, loader: { config: vi.fn() } };
});

/** FileTree: flat list stub (the panel only asks it to render/select files). */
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

/** workflowService: the lazy file reader resolves to an empty buffer. */
vi.mock('@/workflowService', () => {
  const getFileContent = vi.fn(async () => '');
  return { __esModule: true, workflowService: { getFileContent }, default: { getFileContent } };
});

// ---------------------------------------------------------------------------
// Fixtures (shapes cribbed from hooks/useTofuStages.test.tsx + tests/TofuPlanOutput.test.tsx)
// ---------------------------------------------------------------------------

const SID = 'gt3-job-1';
const TOKEN = 'test.jwt.token';
const PLAN_SHA = '9f2c1ab7de4405ce8b1d0a3f6c7e5129b8aa4d0f36cc7be12905fd8a74c63e10';
const APPROVED_AT = '2026-12-08T16:04:11Z';
const FORBIDDEN_DETAIL = 'Not authorized for this tofu session';
const NO_PLAN_DETAIL =
  'No plan recorded for this session; run Format → Init → Validate → Plan first.';
const APPLY_GATE_DENIAL =
  'Approval is bound to a stale plan sha256 — re-run the plan stage and approve the current plan.';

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

const STAGE_RESULT: Record<string, Record<string, unknown>> = {
  fmt: { ...BASE_RESULT, stage: 'fmt', exit_code: 0, ok: true, duration_ms: 18 },
  init: { ...BASE_RESULT, stage: 'init', exit_code: 0, ok: true, duration_ms: 45 },
  validate: { ...BASE_RESULT, stage: 'validate', exit_code: 0, ok: true, duration_ms: 31 },
  // P2b: SecurityOutcome dict shape — no `ok` field; verdict drives the gate.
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
    artifacts: {
      tfplan: `/workspace/sandboxes/${SID}/terraform.tfplan`,
      planned_add: 3,
      planned_change: 0,
      planned_destroy: 0,
    },
  },
  apply: {
    ...BASE_RESULT,
    stage: 'apply',
    exit_code: 0,
    ok: true,
    duration_ms: 900,
    artifacts: { added: 3, changed: 0, destroyed: 0 },
  },
};

/** Three "add" resources — the REAL_PLAN fixture shape, scaled down. */
const PLAN_DOCUMENT = {
  format_version: '1.2',
  terraform_version: '1.12.5',
  timestamp: '2026-12-08T16:02:58Z',
  planned_add: 3,
  planned_change: 0,
  planned_destroy: 0,
  resource_summary: { add: 3, change: 0, destroy: 0, no_op: 0, read: 0, total: 3 },
  resources_truncated: false,
  output_changes: 0,
  resources: [
    {
      address: 'aws_s3_bucket.assets',
      type: 'aws_s3_bucket',
      name: 'assets',
      provider_name: 'registry.opentofu.org/hashicorp/aws',
      mode: 'managed',
      actions: ['create'],
      category: 'add',
      attributes: { added: ['bucket', 'versioning'], removed: [], updated: [], unchanged: 0 },
    },
    {
      address: 'aws_dynamodb_table.users',
      type: 'aws_dynamodb_table',
      name: 'users',
      provider_name: 'registry.opentofu.org/hashicorp/aws',
      mode: 'managed',
      actions: ['create'],
      category: 'add',
      attributes: { added: ['name', 'hash_key'], removed: [], updated: [], unchanged: 0 },
    },
    {
      address: 'aws_sqs_queue.jobs',
      type: 'aws_sqs_queue',
      name: 'jobs',
      provider_name: 'registry.opentofu.org/hashicorp/aws',
      mode: 'managed',
      actions: ['create'],
      category: 'add',
      attributes: { added: ['name', 'delay_seconds'], removed: [], updated: [], unchanged: 0 },
    },
  ],
};

// ---------------------------------------------------------------------------
// Fake transport
// ---------------------------------------------------------------------------

interface CallRecord {
  url: string;
  method: string;
}

interface ScenarioState {
  /** Whether the sandbox already holds a reviewable plan (GET /plan 404 otherwise). */
  planRecorded: boolean;
  /** Current approval state the plan read reports back. */
  approved: boolean;
}

interface ScenarioOverrides {
  planRecorded?: boolean;
  approved?: boolean;
  /** Force every stage POST to this status (403 / 429 / …). */
  stageStatus?: number;
  /** Force GET /plan to this status (404 is the benign "no plan yet"). */
  planReadStatus?: number;
  /** Force POST …/apply to this status (409 = the human gate refusing). */
  applyStatus?: number;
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

const planBody = (state: ScenarioState) => ({
  session_id: SID,
  plan: PLAN_DOCUMENT,
  resource_summary: PLAN_DOCUMENT.resource_summary,
  plan_sha256: PLAN_SHA,
  approved: state.approved,
  approval: state.approved
    ? { approved_by: 'tester', approved_at: APPROVED_AT, comment: null }
    : null,
  artifacts: { plan_minio_key: null, tfplan_minio_key: null },
});

const route = (url: string, method: string, state: ScenarioState, ov: ScenarioOverrides): Promise<Response> => {
  const marker = url.indexOf('/api/tofu/');
  if (marker >= 0) {
    const path = url.slice(marker); // '/api/tofu/<sid>/…'

    if (method === 'GET' && path.endsWith('/status')) return jsonResponse(200, statusBody());

    if (method === 'GET' && path.endsWith('/plan')) {
      if (ov.planReadStatus) return jsonResponse(ov.planReadStatus, { detail: NO_PLAN_DETAIL });
      if (!state.planRecorded) return jsonResponse(404, { detail: NO_PLAN_DETAIL });
      return jsonResponse(200, planBody(state));
    }

    if (method === 'POST' && path.endsWith('/plan/approve')) {
      state.approved = true;
      return jsonResponse(200, {
        session_id: SID,
        approved: true,
        plan_sha256: PLAN_SHA,
        approval: { approved_by: 'tester', approved_at: APPROVED_AT, comment: null },
      });
    }

    if (method === 'POST' && path.endsWith('/plan/revoke')) {
      state.approved = false;
      return jsonResponse(200, { session_id: SID, approved: false, revoked: true });
    }

    // VFY-3.4: the simulated-apply section probes /sim-report, /sim-status,
    // /sim-templates, … on mount. Answer every sim path we do not simulate with a
    // BENIGN 404 — the panel must degrade to a calm inline note, never crash.
    if (/\/sim-[a-z-]+\/?$/.test(path)) return jsonResponse(404, { detail: 'not found' });

    const stage = /(fmt|init|validate|security|plan|apply)$/.exec(path)?.[1];
    if (stage) {
      if (stage === 'apply' && ov.applyStatus) {
        return jsonResponse(ov.applyStatus, { detail: APPLY_GATE_DENIAL });
      }
      if (ov.stageStatus) return jsonResponse(ov.stageStatus, { detail: FORBIDDEN_DETAIL });
      // Recording a plan is what turns the later GET /plan from 404 into a document.
      if (stage === 'plan') state.planRecorded = true;
      return jsonResponse(200, STAGE_RESULT[stage]);
    }
  }

  // Anything unrelated (repositories, model configs, code saves…) is benign plumbing.
  return jsonResponse(200, {});
};

const installFetch = (overrides: ScenarioOverrides = {}): CallRecord[] => {
  const state: ScenarioState = {
    planRecorded: overrides.planRecorded === true,
    approved: overrides.approved === true,
  };
  const calls: CallRecord[] = [];
  const impl = vi.fn((input: unknown, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : String(input);
    const method = (init?.method || 'GET').toUpperCase();
    calls.push({ url, method });
    return route(url, method, state, overrides);
  });
  vi.stubGlobal('fetch', impl);
  return calls;
};

const tofuCalls = (calls: CallRecord[], suffix: string, method?: string) =>
  calls.filter(
    (call) => call.url.includes('/api/tofu/') && call.url.endsWith(suffix) && (!method || call.method === method)
  );

// ---------------------------------------------------------------------------
// Rendering + stage-rail helpers
// ---------------------------------------------------------------------------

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

/** Fire one stage through the T8 runStageRequest seam and await its verdict. */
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

/** Walk the prerequisite chain the gates insist on, up to `stop`. */
const runChainUpTo = async (rerender: (ui: React.ReactElement) => void, stop: string) => {
  const order = ['format', 'init', 'validate', 'security', 'plan', 'apply'];
  for (const stage of order.slice(0, order.indexOf(stop) + 1)) {
    await runStageViaSeam(rerender, stage);
  }
};

// ---------------------------------------------------------------------------
// Suite
// ---------------------------------------------------------------------------

describe('MonacoWorkspacePanel - OpenTofu flow against a mocked API', () => {
  let originalScrollTo: typeof window.scrollTo;

  beforeEach(() => {
    localStorage.setItem('iacgenie_token', TOKEN);
    // jsdom throws "Not implemented" for window.scrollTo; expanding a panel trips it.
    originalScrollTo = window.scrollTo;
    window.scrollTo = (() => undefined) as typeof window.scrollTo;
    toastMock.success.mockClear();
    toastMock.error.mockClear();
    onRunbar.mockClear();
    stageNonce = 0;
    // The supplementary WS mirror must never dial out from jsdom; REST is the truth.
    vi.stubGlobal('WebSocket', undefined);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.scrollTo = originalScrollTo;
    localStorage.clear();
  });

  it('scenario 1 - happy path: stages run on the real session, the plan re-read lands, no alarm', async () => {
    const calls = installFetch();
    const { rerender } = render(panelJsx());
    expect(screen.getByTestId('monaco-stub')).toBeInTheDocument();

    await runChainUpTo(rerender, 'plan');

    // Every tofu call is addressed to OUR workspace session - no stray hardcoded ids.
    const tofuUrls = calls.filter((call) => call.url.includes('/api/tofu/')).map((call) => call.url);
    expect(tofuUrls.length).toBeGreaterThan(0);
    for (const url of tofuUrls) expect(url).toContain(`/api/tofu/${SID}/`);
    expect(tofuCalls(calls, `/${SID}/plan`, 'POST')).toHaveLength(1);

    // The plan stage succeeding re-reads GET /plan (server truth stays authoritative;
    // the document itself is rendered by the SHELL now, not the panel).
    await waitFor(() => expect(tofuCalls(calls, `/${SID}/plan`, 'GET').length).toBeGreaterThanOrEqual(1));
    // A healthy run must not raise the session-notice banner.
    expect(screen.queryAllByRole('alert')).toHaveLength(0);

    // The Runbar seam tracked every verdict of the chain.
    const last = onRunbar.mock.calls.at(-1)?.[0] as RunbarState;
    for (const id of ['format', 'init', 'validate', 'security', 'plan']) {
      expect(last.stageStates[id]?.status).toBe('success');
    }
  });

  it('scenario 2 - 403 on a stage raises a role="alert" banner phrased from the server detail', async () => {
    const calls = installFetch({ stageStatus: 403 });
    const { rerender } = render(panelJsx());

    await runStageViaSeam(rerender, 'format', 'failed');

    const banner = await screen.findByRole('alert');
    expect(banner.textContent).toContain(FORBIDDEN_DETAIL);
    expect(within(banner).getByText(FORBIDDEN_DETAIL)).toBeInTheDocument();
    expect(
      within(banner).getByText('Switch to a workspace session you own, or sign in again.')
    ).toBeInTheDocument();
    expect(banner.textContent).toContain('(HTTP 403)');

    expect(tofuCalls(calls, `/${SID}/fmt`, 'POST')).toHaveLength(1);

    // Dismissable by hand - and dismissing never retries the stage.
    fireEvent.click(within(banner).getByRole('button', { name: /dismiss notification/i }));
    await waitFor(() => expect(screen.queryAllByRole('alert')).toHaveLength(0));
    expect(tofuCalls(calls, `/${SID}/fmt`, 'POST')).toHaveLength(1);
  });

  it('scenario 3 - a 404 on GET /plan stays benign: no alert banner', async () => {
    const calls = installFetch({ planReadStatus: 404 });
    render(panelJsx());

    // The mount-time plan read happened and its 404 is treated as "no plan yet".
    await waitFor(() => expect(tofuCalls(calls, `/${SID}/plan`, 'GET').length).toBeGreaterThanOrEqual(1));
    expect(screen.getByTestId('monaco-stub')).toBeInTheDocument();
    expect(screen.queryAllByRole('alert')).toHaveLength(0);
  });

  it('scenario 4 - a 409 apply gate quotes the server reason and reloads the plan', async () => {
    // The client gate mirrors the server; the honest trigger for the server refusal is
    // the stale-approval race: the read says approved, `check_apply_gate` disagrees.
    const calls = installFetch({ planRecorded: true, approved: true, applyStatus: 409 });
    const { rerender } = render(panelJsx());

    await runChainUpTo(rerender, 'plan');

    const plansBeforeApply = tofuCalls(calls, `/${SID}/plan`, 'GET').length;

    // VFY-3.4: the runStageRequest seam routes requiresApproval stages through the
    // Floci confirmation dialog - no execution until the operator confirms.
    stageNonce += 1;
    rerender(panelJsx({ stageId: 'apply', nonce: stageNonce }));
    fireEvent.click(await screen.findByTestId('sim-apply-confirm'));

    await waitFor(() => expect(tofuCalls(calls, `/${SID}/apply`, 'POST')).toHaveLength(1));
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect((await screen.findByRole('alert')).textContent).toContain(APPLY_GATE_DENIAL);
    await waitFor(() => expect(toastMock.error).toHaveBeenCalledWith(APPLY_GATE_DENIAL));

    // The gate refusal forced a plan re-read - a second GET /plan behind the POST.
    await waitFor(
      () => expect(tofuCalls(calls, `/${SID}/plan`, 'GET').length).toBeGreaterThan(plansBeforeApply),
      { timeout: 4000 }
    );
  });
});

describe('classifyTofuHttpFailure', () => {
  it('parses the describeTransportError envelope into status + detail', () => {
    expect(
      classifyTofuHttpFailure('tofu validate request failed (HTTP 403): Not authorized for this tofu session')
    ).toEqual({ status: 403, detail: 'Not authorized for this tofu session' });
  });

  it('parses the TofuPlanError/ensureOk envelope and keeps trailing clauses', () => {
    expect(
      classifyTofuHttpFailure(
        `tofu plan approval failed (HTTP 409): ${APPLY_GATE_DENIAL}`
      )
    ).toEqual({ status: 409, detail: APPLY_GATE_DENIAL });
    expect(
      classifyTofuHttpFailure('tofu plan request failed (HTTP 429): Rate limited — retry after 30s')
    ).toEqual({ status: 429, detail: 'Rate limited — retry after 30s' });
  });

  it('falls back to the whole message when the envelope is missing', () => {
    expect(classifyTofuHttpFailure('Sign in required to read tofu plan data.')).toEqual({
      status: null,
      detail: 'Sign in required to read tofu plan data.',
    });
    expect(classifyTofuHttpFailure('Network error: failed to fetch')).toEqual({
      status: null,
      detail: 'Network error: failed to fetch',
    });
  });

  it('keeps the status when an envelope has no colon-separated reason', () => {
    expect(classifyTofuHttpFailure('tofu fmt returned no parsable stage result (HTTP 502)')).toEqual({
      status: 502,
      detail: 'tofu fmt returned no parsable stage result (HTTP 502)',
    });
  });

  it('reports status null for empty input', () => {
    expect(classifyTofuHttpFailure(null)).toEqual({ status: null, detail: '' });
    expect(classifyTofuHttpFailure(undefined)).toEqual({ status: null, detail: '' });
    expect(classifyTofuHttpFailure('   ')).toEqual({ status: null, detail: '' });
  });
});
