// SPDX-License-Identifier: MPL-2.0
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import {
  describeSuccess,
  renderFailure,
  useTofuStages,
} from './useTofuStages';
import type { TofuStageLogEntry, TofuStageResult } from './useTofuStages';

// ---------------------------------------------------------------------------
// Fixtures mirroring the real VFY-0.4 payloads
// ---------------------------------------------------------------------------

const BASE_RESULT = {
  attempt: 1,
  stdout_tail: '',
  stderr_tail: '',
  diagnostics: [],
  artifacts: {},
  log_ref: '/workspace/sandboxes/_logs/sess-1/tofu_fmt.log',
  session_id: 'sess-1',
  files_saved: 0,
};

const FMT_OK = { ...BASE_RESULT, stage: 'fmt', exit_code: 0, ok: true, duration_ms: 18 };
const INIT_OK = {
  ...BASE_RESULT,
  stage: 'init',
  exit_code: 0,
  ok: true,
  duration_ms: 45,
  stdout_tail: 'Initializing provider plugins...\nOpenTofu has been successfully initialized!',
};
const VALIDATE_OK = {
  ...BASE_RESULT,
  stage: 'validate',
  exit_code: 0,
  ok: true,
  duration_ms: 31,
  stdout_tail: '{"format_version":"1.0","valid":true,"error_count":0,"diagnostics":[]}',
};
const VALIDATE_BROKEN = {
  ...BASE_RESULT,
  stage: 'validate',
  exit_code: 1,
  ok: false,
  duration_ms: 42,
  diagnostics: [
    {
      severity: 'error',
      message: 'Reference to undeclared input variable',
      file: 'zz_undefined.tf',
      line: 2,
      column: 11,
      snippet: '  value = var.this_variable_does_not_exist',
    },
  ],
};
const SECURITY_OK = {
  stage: 'security',
  verdict: 'pass',
  findings: [],
  severity_counts: {},
  meta: {},
  warnings: [],
  reasons: [],
  session_id: 'sess-1',
  blocking: false,
};
const PLAN_OK = {
  ...BASE_RESULT,
  stage: 'plan',
  exit_code: 0,
  ok: true,
  duration_ms: 121,
  artifacts: {
    tfplan: '/workspace/sandboxes/sess-1/terraform.tfplan',
    planned_add: 3,
    planned_change: 0,
    planned_destroy: 0,
  },
};
const APPLY_OK = {
  ...BASE_RESULT,
  stage: 'apply',
  exit_code: 0,
  ok: true,
  duration_ms: 900,
  artifacts: {
    added: 3,
    changed: 0,
    destroyed: 0,
    summary: 'Apply complete! Resources: 3 added, 0 changed, 0 destroyed.',
  },
};
const STATUS_BODY = {
  session_id: 'sess-1',
  workspace_exists: true,
  file_count: 1,
  files: ['main.tf'],
  last_stage: null,
  runner: { workspace_root: '/workspace/sandboxes', max_concurrency: 4 },
};

const RESULT_BY_STAGE: Record<string, unknown> = {
  fmt: FMT_OK,
  init: INIT_OK,
  validate: VALIDATE_OK,
  security: SECURITY_OK,
  plan: PLAN_OK,
  apply: APPLY_OK,
};

// ---------------------------------------------------------------------------
// Harness helpers
// ---------------------------------------------------------------------------

const jsonOk = (obj: unknown, status = 200) =>
  Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (h: string) => (h === 'Retry-After' ? '30' : null) },
    json: () => Promise.resolve(obj),
  }) as Promise<Response>;

interface RecordedCall {
  url: string;
  method: string;
  headers: Record<string, string>;
  body: Record<string, unknown>;
  rawBody: string;
}

interface FetchHarness {
  calls: RecordedCall[];
  posts: RecordedCall[];
  responder: (url: string, init: RequestInit | undefined) => Promise<Response>;
}

const buildFetch = (
  responder?: (url: string, init: RequestInit | undefined) => Promise<Response>
): FetchHarness => {
  const calls: RecordedCall[] = [];
  const impl = vi.fn((url: string, init?: RequestInit) => {
    let rawBody = '';
    let parsed: Record<string, unknown> = {};
    try {
      rawBody = typeof init?.body === 'string' ? init.body : '';
      parsed = rawBody ? (JSON.parse(rawBody) as Record<string, unknown>) : {};
    } catch {
      parsed = {};
    }
    calls.push({
      url,
      method: (init?.method || 'GET').toUpperCase(),
      headers: (init?.headers || {}) as Record<string, string>,
      body: parsed,
      rawBody,
    });
    const activeResponder = responder || defaultResponder;
    return activeResponder(url, init);
  });
  return {
    calls,
    get posts() {
      return calls.filter((call) => call.method === 'POST');
    },
    responder: impl,
  };
};

const defaultResponder = (url: string): Promise<Response> => {
  if (url.endsWith('/status')) return jsonOk(STATUS_BODY);
  const stage = url.split('/').pop() || '';
  const fixture = RESULT_BY_STAGE[stage];
  if (fixture) return jsonOk(fixture);
  return jsonOk({ ...BASE_RESULT, stage, exit_code: 0, ok: true, duration_ms: 1 });
};

const stageStatus = (
  result: { current: { stages: Array<{ id: string; status: string; errorLog?: string }> } },
  id: string
): string | undefined => result.current.stages.find((stage) => stage.id === id)?.status;

const stageError = (
  result: { current: { stages: Array<{ id: string; status: string; errorLog?: string }> } },
  id: string
): string | undefined => result.current.stages.find((stage) => stage.id === id)?.errorLog;

const MAIN_FILE = { path: 'main.tf', content: 'resource "null_resource" "one" {}\n' };
const SECOND_FILE = { path: 'variables.tf', content: 'variable "region" {\n  default = "eu-west-1"\n}\n' };

describe('useTofuStages', () => {
  let logs: TofuStageLogEntry[];
  let fetchHarness: FetchHarness;

  const renderTofu = (
    overrides: Partial<{
      sessionId: string | null;
      files: Array<{ path: string; content: string }>;
    }> = {}
  ) => {
    const files = overrides.files === undefined ? [MAIN_FILE] : overrides.files;
    return renderHook(() =>
      useTofuStages({
        sessionId: overrides.sessionId === undefined ? 'sess-1' : overrides.sessionId,
        getFiles: () => files,
        onLog: (entry) => {
          logs.push(entry);
        },
      })
    );
  };

  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test-token');
    logs = [];
    fetchHarness = buildFetch();
    vi.stubGlobal('fetch', fetchHarness.responder);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('runs the real fmt endpoint with bearer auth and reports server truth', async () => {
    const { result } = renderTofu();

    let ok = false;
    await act(async () => {
      ok = await result.current.runStage('format');
    });

    expect(ok).toBe(true);
    const post = fetchHarness.posts.find((call) => call.url.endsWith('/api/tofu/sess-1/fmt'));
    expect(post).toBeDefined();
    expect(post?.headers.Authorization).toBe('Bearer test-token');
    expect(post?.headers['Content-Type']).toBe('application/json');
    expect(post?.body.files).toEqual([MAIN_FILE]);
    expect(post?.body.attempt).toBe(1);
    expect(stageStatus(result, 'format')).toBe('success');
    expect(result.current.isExecuting).toBe(false);

    const statuses = logs.filter((entry) => entry.stage === 'tofu_fmt').map((entry) => entry.status);
    expect(statuses).toContain('running');
    expect(statuses).toContain('success');
    const successLog = logs.find((entry) => entry.stage === 'tofu_fmt' && entry.status === 'success');
    expect(successLog?.message).toContain('tofu fmt finished');
    expect(successLog?.message).toContain('18 ms');
  });

  it('surfaces diagnostics from a failed validate as file:line:column', async () => {
    const harness = buildFetch((url) =>
      url.endsWith('/validate') ? jsonOk(VALIDATE_BROKEN) : defaultResponder(url)
    );
    vi.stubGlobal('fetch', harness.responder);
    const { result } = renderTofu();

    await act(async () => {
      await result.current.runStage('format');
    });
    await act(async () => {
      await result.current.runStage('init');
    });

    let ok = true;
    await act(async () => {
      ok = await result.current.runStage('validate');
    });

    expect(ok).toBe(false);
    expect(stageStatus(result, 'validate')).toBe('failed');
    const errorLog = stageError(result, 'validate') || '';
    expect(errorLog).toContain('Reference to undeclared input variable');
    expect(errorLog).toContain('zz_undefined.tf:2:11');
    expect(errorLog).toContain('↳');
  });

  it('gates stages on the observed prerequisite chain', async () => {
    const { result } = renderTofu();

    expect(result.current.eligibility.format.enabled).toBe(true);
    expect(result.current.eligibility.init.enabled).toBe(false);
    expect(result.current.eligibility.init.reason).toMatch(/Format/);
    expect(result.current.eligibility.validate.enabled).toBe(false);
    expect(result.current.eligibility.plan.enabled).toBe(false);
    expect(result.current.eligibility.apply.enabled).toBe(false);
    expect(result.current.eligibility.apply.reason).toMatch(/Plan/);

    await act(async () => {
      await result.current.runStage('format');
    });
    expect(result.current.eligibility.init.enabled).toBe(true);
    expect(result.current.eligibility.validate.enabled).toBe(false);

    await act(async () => {
      await result.current.runStage('init');
    });
    await act(async () => {
      await result.current.runStage('validate');
    });
    // P2b: Security now sits between Validate and Plan.
    expect(result.current.eligibility.security.enabled).toBe(true);
    expect(result.current.eligibility.plan.enabled).toBe(false);
    await act(async () => {
      await result.current.runStage('security');
    });
    expect(result.current.eligibility.plan.enabled).toBe(true);
    expect(result.current.eligibility.apply.enabled).toBe(false);

    await act(async () => {
      await result.current.runStage('plan');
    });
    expect(result.current.eligibility.apply.enabled).toBe(true);
  });

  it('reports HTTP 429 with the Retry-After hint', async () => {
    const harness = buildFetch((url) =>
      url.endsWith('/fmt') ? jsonOk({ detail: 'Too many tofu requests' }, 429) : defaultResponder(url)
    );
    vi.stubGlobal('fetch', harness.responder);
    const { result } = renderTofu();

    await act(async () => {
      await result.current.runStage('format');
    });

    expect(stageStatus(result, 'format')).toBe('failed');
    const errorLog = stageError(result, 'format') || '';
    expect(errorLog).toContain('Too many tofu requests');
    expect(errorLog).toContain('30');
    expect(errorLog).toContain('HTTP 429');
  });

  it('flush-saves only the delta of editor buffers', async () => {
    // Mutated in place: the hook snapshots the editor on every run.
    const files = [MAIN_FILE, SECOND_FILE];
    const { result } = renderTofu({ files });

    await act(async () => {
      await result.current.runStage('format');
    });
    expect(fetchHarness.posts[0]?.body.files).toHaveLength(2);

    // Unchanged buffers: nothing to flush.
    await act(async () => {
      await result.current.runStage('format');
    });
    const second = fetchHarness.posts[1]?.body as { files?: unknown[] };
    expect(second.files === undefined || (second.files as unknown[]).length === 0).toBe(true);

    // One edited buffer: exactly that file travels.
    files.splice(
      0,
      files.length,
      { path: MAIN_FILE.path, content: 'resource "null_resource" "one" { triggers = null }\n' },
      SECOND_FILE
    );
    await act(async () => {
      await result.current.runStage('format');
    });
    const third = fetchHarness.posts[2]?.body.files as Array<{ path: string }> | undefined;
    expect(third).toHaveLength(1);
    expect(third?.[0].path).toBe('main.tf');
  });

  it('never uploads blank editor buffers', async () => {
    const { result } = renderTofu({ files: [{ path: 'a.tf', content: '' }, MAIN_FILE] });

    await act(async () => {
      await result.current.runStage('format');
    });

    const sent = fetchHarness.posts[0]?.body.files as Array<{ path: string }> | undefined;
    expect(sent?.some((file) => file.path === 'a.tf')).toBe(false);
    expect(sent?.map((file) => file.path)).toEqual(['main.tf']);
    expect(logs.some((entry) => entry.message.includes('not loaded in the editor'))).toBe(true);
  });

  it('mirrors autonomous pipeline events over the supplementary websocket', async () => {
    class WebSocketStub {
      static instances: WebSocketStub[] = [];
      url: string;
      onopen: (() => void) | null = null;
      onmessage: ((event: { data: string }) => void) | null = null;
      onerror: (() => void) | null = null;
      onclose: (() => void) | null = null;
      closed = false;

      constructor(url: string) {
        this.url = url;
        WebSocketStub.instances.push(this);
      }

      send(): void {
        // the mirror is receive-only
      }

      close(): void {
        this.closed = true;
      }
    }
    vi.stubGlobal('WebSocket', WebSocketStub);

    const { result } = renderTofu();
    expect(WebSocketStub.instances).toHaveLength(1);
    expect(WebSocketStub.instances[0].url).toContain('/api/workflow/sess-1/ws');

    act(() => {
      WebSocketStub.instances[0].onopen?.();
    });
    expect(result.current.wsMirrored).toBe(true);

    act(() => {
      WebSocketStub.instances[0].onmessage?.({
        data: JSON.stringify({
          type: 'stage_finished',
          session_id: 'sess-1',
          data: { stage: 'validate', ok: false, duration_ms: 12, exit_code: 1 },
        }),
      });
    });
    expect(stageStatus(result, 'validate')).toBe('failed');
    expect(stageError(result, 'validate')).toContain('Autonomous Validate failed');

    act(() => {
      WebSocketStub.instances[0].onmessage?.({
        data: JSON.stringify({ error: 'SESSION_NOT_FOUND', message: 'no such workflow session' }),
      });
    });
    expect(result.current.wsMirrored).toBe(false);
    expect(WebSocketStub.instances[0].closed).toBe(true);

    delete (globalThis as { WebSocket?: unknown }).WebSocket;
  });

  it('returns stages to idle when the run is cancelled', async () => {
    const hangingPost = (_url: string, init?: RequestInit): Promise<Response> =>
      new Promise<Response>((_resolve, reject) => {
        const signal = init?.signal;
        if (signal) {
          signal.addEventListener(
            'abort',
            () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' })),
            { once: true }
          );
        }
      });
    const harness = buildFetch((url, init) =>
      url.endsWith('/status') ? jsonOk(STATUS_BODY) : hangingPost(url, init)
    );
    vi.stubGlobal('fetch', harness.responder);
    const { result } = renderTofu();

    let pending: Promise<boolean> | undefined;
    act(() => {
      pending = result.current.runStage('format');
    });
    await waitFor(() => expect(stageStatus(result, 'format')).toBe('running'));

    act(() => {
      result.current.cancel();
    });
    await act(async () => {
      await pending;
    });

    expect(stageStatus(result, 'format')).toBe('idle');
    expect(result.current.isExecuting).toBe(false);
    expect(logs.some((entry) => entry.message.includes('Cancellation requested'))).toBe(true);
  });

  it('stops the sequential pipeline at the first failing stage', async () => {
    const harness = buildFetch((url) =>
      url.endsWith('/init') ? jsonOk(INIT_OK) : url.endsWith('/validate') ? jsonOk(VALIDATE_BROKEN) : defaultResponder(url)
    );
    vi.stubGlobal('fetch', harness.responder);
    const { result } = renderTofu();

    let ok = true;
    await act(async () => {
      ok = await result.current.runAll();
    });

    expect(ok).toBe(false);
    expect(stageStatus(result, 'format')).toBe('success');
    expect(stageStatus(result, 'init')).toBe('success');
    expect(stageStatus(result, 'validate')).toBe('failed');
    expect(stageStatus(result, 'plan')).toBe('idle');
    expect(stageStatus(result, 'apply')).toBe('idle');
    const pipelineLog = logs.find((entry) => entry.stage === 'tofu_pipeline');
    expect(pipelineLog?.status).toBe('error');
    expect(pipelineLog?.message).toContain('Pipeline stopped at Validate');
    // The chain never reached the plan endpoint.
    expect(fetchHarness.posts.some((call) => call.url.endsWith('/plan'))).toBe(false);
  });

  it('keeps every stage gated when no session is connected', async () => {
    const { result } = renderTofu({ sessionId: null });

    expect(result.current.ready).toBe(false);
    expect(result.current.eligibility.format.enabled).toBe(false);
    expect(result.current.eligibility.format.reason).toBe('No workspace session connected');

    let ok = true;
    await act(async () => {
      ok = await result.current.runStage('format');
    });
    expect(ok).toBe(false);
    expect(fetchHarness.posts).toHaveLength(0);
    expect(logs.some((entry) => entry.message.includes('cannot run OpenTofu stages'))).toBe(true);
  });

  it('ignores websocket frames from other sessions and unmapped event types', async () => {
    class QuietSocket {
      static instances: QuietSocket[] = [];
      url: string;
      onopen: (() => void) | null = null;
      onmessage: ((event: { data: string }) => void) | null = null;
      onerror: (() => void) | null = null;
      onclose: (() => void) | null = null;

      constructor(url: string) {
        this.url = url;
        QuietSocket.instances.push(this);
      }

      send(): void {
        // receive-only mirror
      }

      close(): void {
        // no-op
      }
    }
    vi.stubGlobal('WebSocket', QuietSocket);
    const debugSpy = vi.spyOn(console, 'debug').mockImplementation(() => undefined);

    const { result } = renderTofu();
    const socket = QuietSocket.instances[QuietSocket.instances.length - 1];

    act(() => {
      socket.onmessage?.({ data: 'not-json-at-all' });
      socket.onmessage?.({
        data: JSON.stringify({ type: 'stage_finished', session_id: 'someone-else', data: { stage: 'validate', ok: false } }),
      });
      socket.onmessage?.({ data: JSON.stringify({ type: 'who_knows', session_id: 'sess-1', data: {} }) });
    });

    expect(stageStatus(result, 'validate')).toBe('idle');
    expect(result.current.wsMirrored).toBe(false);

    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({ type: 'repair_attempt', session_id: 'sess-1', data: { n: 2, stage: 'validate' } }),
      });
    });
    expect(stageStatus(result, 'validate')).toBe('running');
    expect(logs.some((entry) => entry.message.includes('self-repair attempt #2'))).toBe(true);
    expect(debugSpy).toHaveBeenCalled(); // malformed frames are logged, never thrown

    debugSpy.mockRestore();
    delete (globalThis as { WebSocket?: unknown }).WebSocket;
  });

  it('reconciles the ledger from the server status snapshot on mount', async () => {
    const harness = buildFetch((url) =>
      url.endsWith('/status')
        ? jsonOk({ ...STATUS_BODY, last_stage: { ...INIT_OK, stage: 'init', ok: true } })
        : defaultResponder(url)
    );
    vi.stubGlobal('fetch', harness.responder);
    const { result } = renderTofu();

    // Only the server's last stage is adopted — upstream stages keep demanding
    // their own local proof, and stages below stay locked.
    await waitFor(() => expect(result.current.eligibility.validate.enabled).toBe(true));
    expect(result.current.eligibility.init.enabled).toBe(false);
    expect(result.current.eligibility.init.reason).toMatch(/Format/);
    expect(result.current.eligibility.plan.enabled).toBe(false);
    expect(result.current.eligibility.apply.enabled).toBe(false);
  });

  it('renders failure and success text purely from server fields', () => {
    const failure = renderFailure(VALIDATE_BROKEN as TofuStageResult);
    expect(failure).toContain('tofu validate failed (exit 1, 42 ms)');
    expect(failure).toContain('[error] Reference to undeclared input variable (zz_undefined.tf:2:11)');

    const quiet = renderFailure({
      ...BASE_RESULT,
      stage: 'apply',
      exit_code: 1,
      ok: false,
      duration_ms: 5,
    } as TofuStageResult);
    expect(quiet).toContain('no output captured');

    expect(describeSuccess('plan', PLAN_OK as TofuStageResult)).toContain(
      'tofu plan: 3 to add, 0 to change, 0 to destroy'
    );
    expect(describeSuccess('apply', APPLY_OK as TofuStageResult)).toContain(APPLY_OK.artifacts.summary);
    expect(
      describeSuccess('plan', { ...PLAN_OK, artifacts: {} } as TofuStageResult)
    ).toContain('resource summary unavailable');
  });
});
