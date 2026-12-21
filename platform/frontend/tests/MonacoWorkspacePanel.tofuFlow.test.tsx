// SPDX-License-Identifier: MPL-2.0
/**
 * GT-3 PART 2/3 — mocked-API integration for the Generator workspace panel.
 *
 * What this file proves (and only this file): the REAL `MonacoWorkspacePanel`, the
 * REAL `useTofuStages` hook and the REAL `services/tofuPlanService` cooperate against
 * a mocked `global.fetch`, so the cues demanded by docs/GENERATOR_TOFU_FLOW_SPEC.md §4
 * are exercised end to end:
 *
 *   1. happy path  — fmt → init → validate → plan against the live session id, the
 *                    drawer auto-opens with the server's summary chips, approve flips
 *                    the pill and toasts the spec's exact sentence.
 *   2. 403         — a forbidden stage produces a role="alert" banner phrased from the
 *                    server detail (+ the failed chip), never a silent swallow.
 *   3. 404 on GET /plan stays BENIGN — "No plan recorded yet.", no alarm.
 *   4. 409 on apply — the human gate's server reason surfaces (banner + toast) and the
 *                    drawer reloads.
 *   5. unit        — classifyTofuHttpFailure envelope parsing.
 *
 * VFY-3.4 note: the panel now mounts the simulated-apply section (which probes a few
 * /sim-* endpoints) and gates DISCRETE Apply-chip clicks behind `SimApplyConfirmModal`.
 * Consequently the apply scenarios click `[data-testid="sim-apply-confirm"]` before
 * asserting the POST, and the fake transport answers unknown /sim-* paths with a benign
 * 404. "Run Pipeline"/runAll stays ungated — no scenario exercises it here.
 *
 * Mocked: monaco (jsdom-hostile), the Monaco React wrappers, FileTree, workflowService
 * and react-hot-toast (spied). Deliberately NOT mocked: tofuPlanService, useTofuStages,
 * TofuWorkflowStatusBar, TofuPlanOutput — they are the subjects under test.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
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

/** The clickable chip node of one stage rail entry (label span's clickable parent). */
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

const chipIsBlocked = (label: string): boolean => chipNode(label)?.classList.contains('cursor-not-allowed') ?? true;

const clickChip = (label: string) => {
  const node = chipNode(label);
  if (!node) throw new Error(`stage chip "${label}" is not rendered`);
  fireEvent.click(node);
};

/** Click a chip and wait until the server verdict painted the bubble emerald. */
const runStageChip = async (label: string) => {
  clickChip(label);
  await waitFor(() => expect(chipShowsColour(label, 'emerald')).toBe(true), { timeout: 4000 });
};

/** Walk the prerequisite chain the eligibility gate insists on, up to `label`. */
const runChainUpTo = async (label: string) => {
  const order = ['Format', 'Init', 'Validate', 'Security', 'Plan', 'Apply'];
  for (const stop of order.slice(0, order.indexOf(label) + 1)) {
    await runStageChip(stop);
  }
};

const drawerHeader = (): HTMLElement => {
  const toggle = screen.getByRole('button', { name: /Plan preview/i });
  const header = toggle.parentElement;
  if (!header) throw new Error('plan drawer header is not rendered');
  return header;
};

// ---------------------------------------------------------------------------
// Suite
// ---------------------------------------------------------------------------

describe('MonacoWorkspacePanel — OpenTofu flow against a mocked API', () => {
  let originalScrollTo: typeof window.scrollTo;

  beforeEach(() => {
    localStorage.setItem('iacgenie_token', TOKEN);
    // jsdom throws "Not implemented" for window.scrollTo; expanding a panel trips it.
    originalScrollTo = window.scrollTo;
    window.scrollTo = (() => undefined) as typeof window.scrollTo;
    toastMock.success.mockClear();
    toastMock.error.mockClear();
    // The supplementary WS mirror must never dial out from jsdom; REST is the truth.
    vi.stubGlobal('WebSocket', undefined);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.scrollTo = originalScrollTo;
    localStorage.clear();
  });

  it('scenario 1 — happy path: stages run on the real session, drawer opens, approve unlocks apply', async () => {
    const calls = installFetch();
    renderPanel();
    expect(screen.getByTestId('stage-runner')).toBeInTheDocument();

    // Rail is interactive once the session + bearer token are visible to the hook.
    await waitFor(() => expect(chipIsBlocked('Format')).toBe(false), { timeout: 4000 });

    await runChainUpTo('Plan');

    // Every tofu call is addressed to OUR workspace session — no stray hardcoded ids.
    const tofuUrls = calls.filter((call) => call.url.includes('/api/tofu/')).map((call) => call.url);
    expect(tofuUrls.length).toBeGreaterThan(0);
    for (const url of tofuUrls) expect(url).toContain(`/api/tofu/${SID}/`);
    expect(tofuCalls(calls, `/${SID}/plan`, 'POST')).toHaveLength(1);

    // The plan stage succeeding re-reads GET /plan; the drawer auto-opens with server truth.
    await waitFor(() => expect(tofuCalls(calls, `/${SID}/plan`, 'GET').length).toBeGreaterThanOrEqual(1));
    // T5: the plan lives in the pipeline ribbon's Plan section — expand the
    // ribbon and activate that section before driving its header toggle.
    fireEvent.click(screen.getByTestId('ribbon-toggle'));
    fireEvent.click(screen.getByTestId('ribbon-section-plan'));
    // Summary chips live in the drawer header; the resource rows prove the BODY
    // auto-opened rather than staying collapsed.
    const header = drawerHeader();
    await waitFor(() => expect(within(header).getByText('+3')).toBeInTheDocument());
    expect(within(header).getByText('~0')).toBeInTheDocument();
    expect(within(header).getByText('\u22120')).toBeInTheDocument(); // −destroy (U+2212)
    expect(within(header).getByText('Awaiting approval')).toBeInTheDocument();
    expect(await screen.findByText('aws_s3_bucket.assets')).toBeInTheDocument();
    // A healthy run must not raise the session-notice banner.
    expect(screen.queryAllByRole('alert')).toHaveLength(0);

    // Approve: TofuPlanOutput's button opens the inline confirm bar, the bar commits.
    fireEvent.click(screen.getByRole('button', { name: /Approve plan/i }));
    fireEvent.click(screen.getByRole('button', { name: /^Confirm & approve$/i }));

    await waitFor(() => expect(tofuCalls(calls, `/${SID}/plan/approve`, 'POST')).toHaveLength(1));
    await waitFor(() =>
      expect(toastMock.success).toHaveBeenCalledWith('Plan approved \u2014 Apply unlocked.')
    );
    await waitFor(() => expect(within(drawerHeader()).getByText('Approved')).toBeInTheDocument());
  });

  it('scenario 2 — 403 on a stage raises a role="alert" banner phrased from the server detail', async () => {
    const calls = installFetch({ stageStatus: 403 });
    renderPanel();

    await waitFor(() => expect(chipIsBlocked('Format')).toBe(false), { timeout: 4000 });
    clickChip('Format');

    const banner = await screen.findByRole('alert');
    expect(banner.textContent).toContain(FORBIDDEN_DETAIL);
    expect(within(banner).getByText(FORBIDDEN_DETAIL)).toBeInTheDocument();
    expect(
      within(banner).getByText('Switch to a workspace session you own, or sign in again.')
    ).toBeInTheDocument();
    expect(banner.textContent).toContain('(HTTP 403)');

    // The chip itself went red and the failure panel picked the log up.
    expect(chipShowsColour('Format', 'bg-red-500')).toBe(true);
    expect(await screen.findByText(/Pipeline stopped at Format/)).toBeInTheDocument();
    expect(tofuCalls(calls, `/${SID}/fmt`, 'POST')).toHaveLength(1);

    // Dismissable by hand — and dismissing never retries the stage.
    fireEvent.click(within(banner).getByRole('button', { name: /dismiss notification/i }));
    await waitFor(() => expect(screen.queryAllByRole('alert')).toHaveLength(0));
    expect(tofuCalls(calls, `/${SID}/fmt`, 'POST')).toHaveLength(1);
  });

  it('scenario 3 — a 404 on GET /plan stays benign: empty drawer, no alert banner', async () => {
    installFetch({ planReadStatus: 404 });
    renderPanel();

    await waitFor(() => expect(chipIsBlocked('Format')).toBe(false), { timeout: 4000 });
    // T5: the plan drawer lives in the pipeline ribbon's Plan section — expand
    // the ribbon and activate that section before driving its header toggle.
    fireEvent.click(screen.getByTestId('ribbon-toggle'));
    fireEvent.click(screen.getByTestId('ribbon-section-plan'));
    fireEvent.click(screen.getByRole('button', { name: /Plan preview/i }));

    expect(await screen.findByText('No plan recorded yet.')).toBeInTheDocument();
    expect(screen.queryAllByRole('alert')).toHaveLength(0);
  });

  it('scenario 4 — a 409 apply gate quotes the server reason and reloads the drawer', async () => {
    // The client gate mirrors the server; the honest trigger for the server refusal is
    // the stale-approval race: the read says approved, `check_apply_gate` disagrees.
    const calls = installFetch({ planRecorded: true, approved: true, applyStatus: 409 });
    renderPanel();

    await waitFor(() => expect(chipIsBlocked('Format')).toBe(false), { timeout: 4000 });
    await runChainUpTo('Plan');

    // Once the fresh plan read lands, Apply becomes runnable client-side.
    await waitFor(() => expect(chipIsBlocked('Apply')).toBe(false), { timeout: 4000 });
    const plansBeforeApply = tofuCalls(calls, `/${SID}/plan`, 'GET').length;
    clickChip('Apply');

    // VFY-3.4: the chip click only opens the Floci confirmation dialog — the apply
    // POST flies once the operator confirms the enumerated (simulated) actions.
    fireEvent.click(await screen.findByTestId('sim-apply-confirm'));

    await waitFor(() => expect(tofuCalls(calls, `/${SID}/apply`, 'POST')).toHaveLength(1));
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect((await screen.findByRole('alert')).textContent).toContain(APPLY_GATE_DENIAL);
    await waitFor(() => expect(toastMock.error).toHaveBeenCalledWith(APPLY_GATE_DENIAL));

    // The gate refusal forced a drawer reload — a second GET /plan behind the POST.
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
