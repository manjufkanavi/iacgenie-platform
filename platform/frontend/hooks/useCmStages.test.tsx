// SPDX-License-Identifier: MPL-2.0
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import {
  CM_STAGE_ENDPOINT,
  CmStageTransportError,
  isCmStageUnavailable,
  requestCmStage,
} from './useCmStages';
import { useStageRuns } from './useStageRuns';
import type { TofuStageLogEntry } from './useTofuStages';
import { STAGE_PIPELINES } from '../constants/stagePipelines';
import { API_BASE } from '../apiBase';

// ---------------------------------------------------------------------------
// Fixtures (mirroring useTofuStages.test.tsx conventions)
// ---------------------------------------------------------------------------

const BASE_RESULT = {
  attempt: 1,
  stdout_tail: '',
  stderr_tail: '',
  diagnostics: [],
  artifacts: {},
  session_id: 'sess-1',
};

const SYNTAX_OK = { ...BASE_RESULT, stage: 'syntax-check', exit_code: 0, ok: true, duration_ms: 12 };
const CHECK_FAILED = {
  ...BASE_RESULT,
  stage: 'check',
  exit_code: 1,
  ok: false,
  duration_ms: 40,
  stderr_tail: 'fatal: [web1]: UNREACHABLE',
};
const CHEF_TEST_NOTE = STAGE_PIPELINES.chef.find((s) => s.id === 'test')!.availabilityNote!;

/** A 2xx answer whose body cannot be parsed (honest-failure fixture). */
const unparsableOk = (status = 200): Promise<Response> =>
  Promise.resolve({
    ok: true,
    status,
    headers: { get: (h: string) => (h === 'Retry-After' ? '30' : null) },
    json: () => Promise.reject(new Error('not json')),
  }) as unknown as Promise<Response>;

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
}

interface FetchHarness {
  calls: RecordedCall[];
  posts: RecordedCall[];
  cmPosts: RecordedCall[];
  responder: ReturnType<typeof vi.fn>;
}

const buildFetch = (
  responder?: (url: string, init: RequestInit | undefined) => Promise<Response>
): FetchHarness => {
  const calls: RecordedCall[] = [];
  const impl = vi.fn((url: string, init?: RequestInit) => {
    let parsed: Record<string, unknown> = {};
    try {
      const rawBody = typeof init?.body === 'string' ? init.body : '';
      parsed = rawBody ? (JSON.parse(rawBody) as Record<string, unknown>) : {};
    } catch {
      parsed = {};
    }
    calls.push({
      url,
      method: (init?.method || 'GET').toUpperCase(),
      headers: (init?.headers || {}) as Record<string, string>,
      body: parsed,
    });
    const activeResponder = responder || defaultResponder;
    return activeResponder(url, init);
  });
  return {
    calls,
    get posts() {
      return calls.filter((call) => call.method === 'POST');
    },
    get cmPosts() {
      return calls.filter((call) => call.url.includes('/cm/'));
    },
    responder: impl,
  };
};

const defaultResponder = (): Promise<Response> =>
  jsonOk({ ...BASE_RESULT, exit_code: 0, ok: true, duration_ms: 1 });

const abortError = (): Error =>
  Object.assign(new Error('The operation was aborted'), { name: 'AbortError' });

/** Fetch double that never settles until its AbortSignal fires. */
const hangingResponder = (_url: string, init?: RequestInit): Promise<Response> =>
  new Promise((_resolve, reject) => {
    const signal = init?.signal;
    if (signal?.aborted) {
      reject(abortError());
      return;
    }
    signal?.addEventListener('abort', () => reject(abortError()));
  });

const MAIN_FILE = { path: 'main.tf', content: 'resource "null_resource" "one" {}\n' };

const stageStatus = (
  result: { current: { tracks: Record<string, { stages: Array<{ id: string; status: string }> }> } },
  tool: string,
  id: string
): string | undefined =>
  result.current.tracks[tool]?.stages.find((stage) => stage.id === id)?.status;

const stageError = (
  result: { current: { tracks: Record<string, { stages: Array<{ id: string; errorLog?: string }> }> } },
  tool: string,
  id: string
): string | undefined =>
  result.current.tracks[tool]?.stages.find((stage) => stage.id === id)?.errorLog;

// ---------------------------------------------------------------------------
// Pure transport module
// ---------------------------------------------------------------------------

describe('useCmStages transport', () => {
  let fetchHarness: FetchHarness;

  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test-token');
    fetchHarness = buildFetch();
    vi.stubGlobal('fetch', fetchHarness.responder);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('builds the /api/tofu/{sid}/cm/{stage} endpoint URL', () => {
    expect(CM_STAGE_ENDPOINT('sess-1', 'syntax-check')).toBe(
      `${API_BASE}/api/tofu/sess-1/cm/syntax-check`
    );
    expect(CM_STAGE_ENDPOINT('sess 1', 'a/b')).toContain('/api/tofu/sess%201/cm/a%2Fb');
  });

  it('isCmStageUnavailable refuses only catalog-unavailable stages', () => {
    const chefTest = STAGE_PIPELINES.chef.find((s) => s.id === 'test')!;
    const cookstyle = STAGE_PIPELINES.chef.find((s) => s.id === 'cookstyle')!;
    expect(isCmStageUnavailable(chefTest)).toBe(true);
    expect(isCmStageUnavailable(cookstyle)).toBe(false);
    expect(chefTest.availabilityNote).toContain('inspec');
    expect(CHEF_TEST_NOTE).toContain('never report success');
  });

  it('requestCmStage posts bearer-authed JSON with the expected shape', async () => {
    fetchHarness = buildFetch(() => jsonOk(SYNTAX_OK));
    vi.stubGlobal('fetch', fetchHarness.responder);

    const body = await requestCmStage({
      sid: 'sess-1',
      stage: 'syntax-check',
      tool: 'ansible',
      projectId: 'proj-1',
      authToken: 'test-token',
    });

    expect(body.ok).toBe(true);
    const post = fetchHarness.posts[0];
    expect(post.url.endsWith('/api/tofu/sess-1/cm/syntax-check')).toBe(true);
    expect(post.method).toBe('POST');
    expect(post.headers.Authorization).toBe('Bearer test-token');
    expect(post.headers['Content-Type']).toBe('application/json');
    expect(post.body).toEqual({ attempt: 1, project_id: 'proj-1' });
  });

  it('non-2xx throws a typed transport error with the verbatim server reason', async () => {
    fetchHarness = buildFetch(() =>
      jsonOk({ detail: { gate: 'cm_cli_availability', message: 'inspec has no executable in it.' } }, 409)
    );
    vi.stubGlobal('fetch', fetchHarness.responder);

    await expect(
      requestCmStage({ sid: 's', stage: 'test', tool: 'chef', authToken: 't' })
    ).rejects.toMatchObject({
      name: 'CmStageTransportError',
      status: 409,
    });
    await expect(
      requestCmStage({ sid: 's', stage: 'test', tool: 'chef', authToken: 't' })
    ).rejects.toThrow(/inspec has no executable in it\./);
  });

  it('an unparsable 2xx body throws with the HTTP status - never success', async () => {
    fetchHarness = buildFetch(() => unparsableOk());
    vi.stubGlobal('fetch', fetchHarness.responder);

    await expect(
      requestCmStage({ sid: 's', stage: 'lint', tool: 'ansible', authToken: 't' })
    ).rejects.toThrow(CmStageTransportError);
    await expect(
      requestCmStage({ sid: 's', stage: 'lint', tool: 'ansible', authToken: 't' })
    ).rejects.toThrow(/\(HTTP 200\)/);
  });
});

// ---------------------------------------------------------------------------
// Adapter behaviour through useStageRuns (CM track wiring)
// ---------------------------------------------------------------------------

describe('useStageRuns CM track (via useCmStages)', () => {
  let logs: TofuStageLogEntry[];
  let fetchHarness: FetchHarness;

  const renderRuns = (overrides: { cmTool?: string | null } = {}) =>
    renderHook(() =>
      useStageRuns({
        sessionId: 'sess-1',
        cmTool: overrides.cmTool ?? 'ansible',
        projectId: 'proj-1',
        getFiles: () => [MAIN_FILE],
        onLog: (entry) => {
          logs.push(entry);
        },
      })
    );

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

  it('runs an ansible stage against the live endpoint and reports server truth', async () => {
    fetchHarness = buildFetch(() => jsonOk(SYNTAX_OK));
    vi.stubGlobal('fetch', fetchHarness.responder);
    const { result } = renderRuns();

    await act(async () => {
      await result.current.runStage('ansible', 'syntax-check');
    });

    expect(stageStatus(result, 'ansible', 'syntax-check')).toBe('success');
    const post = fetchHarness.cmPosts[0];
    expect(post.url.endsWith('/api/tofu/sess-1/cm/syntax-check')).toBe(true);
    expect(post.headers.Authorization).toBe('Bearer test-token');
    expect(post.body.project_id).toBe('proj-1');
  });

  it('ok:false travels as a failed transition with the renderFailure prose', async () => {
    fetchHarness = buildFetch(() => jsonOk(CHECK_FAILED));
    vi.stubGlobal('fetch', fetchHarness.responder);
    const { result } = renderRuns();

    // The chain gates each stage: syntax-check -> lint must succeed before
    // `check` is eligible. One responder that succeeds until `check` fails.
    fetchHarness = buildFetch((url) => {
      const stage = url.split('/').pop() || '';
      if (stage === 'check') return jsonOk(CHECK_FAILED);
      return jsonOk({ ...BASE_RESULT, stage, exit_code: 0, ok: true, duration_ms: 5 });
    });
    vi.stubGlobal('fetch', fetchHarness.responder);
    await act(async () => {
      await result.current.runStage('ansible', 'syntax-check');
      await result.current.runStage('ansible', 'lint');
      await result.current.runStage('ansible', 'check');
    });

    expect(stageStatus(result, 'ansible', 'check')).toBe('failed');
    expect(stageError(result, 'ansible', 'check')).toContain('failed (exit 1');
  });

  it('a structured refusal (non-2xx) surfaces the server reason verbatim', async () => {
    fetchHarness = buildFetch(() =>
      jsonOk({ detail: { message: 'cli_unavailable:inspec - no executable in the pinned image.' } }, 409)
    );
    vi.stubGlobal('fetch', fetchHarness.responder);
    const { result } = renderRuns({ cmTool: 'chef' });

    await act(async () => {
      await result.current.runStage('chef', 'cookstyle');
    });

    expect(stageStatus(result, 'chef', 'cookstyle')).toBe('failed');
    expect(stageError(result, 'chef', 'cookstyle')).toContain('no executable in the pinned image.');
    expect(stageError(result, 'chef', 'cookstyle')).toContain('HTTP 409');
  });

  it('an unparsable body fails honestly with the HTTP status - never success', async () => {
    fetchHarness = buildFetch(() => unparsableOk());
    vi.stubGlobal('fetch', fetchHarness.responder);
    const { result } = renderRuns();

    await act(async () => {
      await result.current.runStage('ansible', 'syntax-check');
    });

    expect(stageStatus(result, 'ansible', 'syntax-check')).toBe('failed');
    expect(stageError(result, 'ansible', 'syntax-check')).toContain('(HTTP 200)');
  });

  it('cancel aborts the in-flight run and lands on idle with Run cancelled.', async () => {
    fetchHarness = buildFetch(hangingResponder);
    vi.stubGlobal('fetch', fetchHarness.responder);
    const { result } = renderRuns();

    let runPromise: Promise<boolean> | null = null;
    await act(async () => {
      runPromise = result.current.runStage('ansible', 'syntax-check');
      await Promise.resolve();
    });
    expect(stageStatus(result, 'ansible', 'syntax-check')).toBe('running');

    await act(async () => {
      result.current.cancel();
      await runPromise;
    });

    expect(stageStatus(result, 'ansible', 'syntax-check')).toBe('idle');
    expect(logs.some((entry) => entry.message === 'Run cancelled.')).toBe(true);
  });

  it('refuses the unavailable chef test stage client-side — ZERO fetch calls', async () => {
    const { result } = renderRuns({ cmTool: 'chef' });
    // Baseline frames issued by the hook itself at mount (tofu-track status
    // read) - NOT attributable to the chef test attempt.
    const baselineCalls = fetchHarness.calls.length;

    await act(async () => {
      await result.current.runStage('chef', 'test');
    });

    // THE honesty criterion: the chef test attempt causes ZERO fetch calls.
    expect(fetchHarness.calls.length).toBe(baselineCalls);
    expect(fetchHarness.cmPosts.length).toBe(0);
    expect(fetchHarness.posts.filter((call) => call.url.includes('/cm/')).length).toBe(0);
    expect(stageStatus(result, 'chef', 'test')).toBe('idle');
    const noteLog = logs.find((entry) => entry.stage === 'cm_test');
    expect(noteLog?.message).toBe(CHEF_TEST_NOTE);
  });

  it('runAll skips unavailable stages and stops at the first failure', async () => {
    // chef chain: cookstyle -> (test skipped) -> converge.
    fetchHarness = buildFetch((url) => {
      const stage = url.split('/').pop() || '';
      if (stage === 'converge') {
        return jsonOk({ ...BASE_RESULT, stage, exit_code: 0, ok: true, duration_ms: 9 });
      }
      return jsonOk({ ...BASE_RESULT, stage, exit_code: 0, ok: true, duration_ms: 4 });
    });
    vi.stubGlobal('fetch', fetchHarness.responder);
    const { result } = renderRuns({ cmTool: 'chef' });

    await act(async () => {
      await result.current.runAll('chef');
    });

    const ran = fetchHarness.cmPosts.map((call) => call.url.split('/').pop());
    expect(ran).toEqual(['cookstyle', 'converge']);
    expect(stageStatus(result, 'chef', 'test')).toBe('idle');

    // Failure halts the chain: an ansible runAll where `check` fails never
    // reaches deploy.
    fetchHarness = buildFetch((url) => {
      const stage = url.split('/').pop() || '';
      if (stage === 'check') {
        return jsonOk(CHECK_FAILED);
      }
      return jsonOk({ ...BASE_RESULT, stage, exit_code: 0, ok: true, duration_ms: 2 });
    });
    vi.stubGlobal('fetch', fetchHarness.responder);
    const secondRender = renderRuns();

    await act(async () => {
      await secondRender.result.current.runAll('ansible');
    });

    const secondRan = fetchHarness.cmPosts.map((call) => call.url.split('/').pop());
    expect(secondRan).toEqual(['syntax-check', 'lint', 'check']);
    expect(stageStatus(secondRender.result, 'ansible', 'deploy')).toBe('idle');
  });
});
