// SPDX-License-Identifier: MPL-2.0
/**
 * useStageRuns.test.tsx — mirrors useTofuStages.test.tsx structure (card T2).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { useStageRuns } from './useStageRuns';
import type { TofuStageLogEntry } from './useTofuStages';
import { STAGE_PIPELINES } from '../constants/stagePipelines';

const CHEF_TEST_NOTE = STAGE_PIPELINES.chef.find((s) => s.id === 'test')!.availabilityNote!;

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
const INIT_OK = { ...BASE_RESULT, stage: 'init', exit_code: 0, ok: true, duration_ms: 45 };
const VALIDATE_BROKEN = {
  ...BASE_RESULT,
  stage: 'validate',
  exit_code: 1,
  ok: false,
  duration_ms: 42,
  diagnostics: [
    { severity: 'error', message: 'Reference to undeclared input variable', file: 'zz.tf', line: 2 },
  ],
};
const SECURITY_OK = { stage: 'security', verdict: 'pass', findings: [], session_id: 'sess-1' };
const PLAN_OK = {
  ...BASE_RESULT,
  stage: 'plan',
  exit_code: 0,
  ok: true,
  duration_ms: 121,
  artifacts: { tfplan: 'x', planned_add: 3, planned_change: 0, planned_destroy: 0 },
};
const APPLY_OK = {
  ...BASE_RESULT,
  stage: 'apply',
  exit_code: 0,
  ok: true,
  duration_ms: 900,
  artifacts: { summary: 'Apply complete!' },
};
const STATUS_BODY = { session_id: 'sess-1', workspace_exists: true, last_stage: null };

const RESULT_BY_STAGE: Record<string, unknown> = {
  fmt: FMT_OK,
  init: INIT_OK,
  validate: { ...BASE_RESULT, stage: 'validate', exit_code: 0, ok: true, duration_ms: 31 },
  security: SECURITY_OK,
  plan: PLAN_OK,
  apply: APPLY_OK,
};

// ---------------------------------------------------------------------------
// Harness helpers (mirrors useTofuStages.test.tsx :175)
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
}

const buildFetch = (
  responder?: (url: string, init: RequestInit | undefined) => Promise<Response>
) => {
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
    responder: impl,
  };
};

const cmOk = (url: string): Promise<Response> => {
  const stage = url.split('/').pop() || '';
  return jsonOk({
    stage,
    exit_code: 0,
    ok: true,
    duration_ms: 7,
    diagnostics: [],
    artifacts: {},
    session_id: 'sess-1',
  });
};

const defaultResponder = (url: string): Promise<Response> => {
  if (url.includes('/api/cm/')) return cmOk(url);
  if (url.endsWith('/status')) return jsonOk(STATUS_BODY);
  const stage = url.split('/').pop() || '';
  const fixture = RESULT_BY_STAGE[stage];
  if (fixture) return jsonOk(fixture);
  return jsonOk({ ...BASE_RESULT, stage, exit_code: 0, ok: true, duration_ms: 1 });
};

const MAIN_FILE = { path: 'main.tf', content: 'resource "null_resource" "one" {}\n' };

const stageStatus = (
  result: { current: { tracks: Record<string, { stages: Array<{ id: string; status: string }> }> } },
  tool: string,
  id: string
): string | undefined =>
  result.current.tracks[tool]?.stages.find((stage) => stage.id === id)?.status;

describe('useStageRuns', () => {
  let logs: TofuStageLogEntry[];
  let fetchHarness: ReturnType<typeof buildFetch>;

  const renderRuns = (
    overrides: { sessionId?: string | null; cmTool?: string | null } = {}
  ) =>
    renderHook(() =>
      useStageRuns({
        sessionId: overrides.sessionId === undefined ? 'sess-1' : overrides.sessionId,
        cmTool: overrides.cmTool ?? null,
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

  it('runs a tofu stage with bearer auth and reports server truth', async () => {
    const { result } = renderRuns();

    await act(async () => {
      await result.current.runStage('opentofu', 'format');
    });

    const post = fetchHarness.posts.find((call) => call.url.endsWith('/api/tofu/sess-1/fmt'));
    expect(post).toBeDefined();
    expect(post?.headers.Authorization).toBe('Bearer test-token');
    expect(stageStatus(result, 'opentofu', 'format')).toBe('success');
    // REST-first (:586 parity): success prose comes from server fields only.
    const successLog = logs.find(
      (entry) => entry.stage === 'tofu_fmt' && entry.status === 'success'
    );
    expect(successLog?.message).toContain('tofu fmt finished');
    expect(successLog?.message).toContain('18 ms');
  });

  it('ansible chain gates stage N until N−1 succeeds (:281 parity)', async () => {
    const { result } = renderRuns({ cmTool: 'ansible' });

    expect(result.current.tracks.ansible.eligibility['syntax-check'].enabled).toBe(true);
    expect(result.current.tracks.ansible.eligibility.lint.enabled).toBe(false);
    expect(result.current.tracks.ansible.eligibility.lint.reason).toMatch(/Syntax check/);
    expect(result.current.tracks.ansible.eligibility.check.enabled).toBe(false);
    expect(result.current.tracks.ansible.eligibility.deploy.enabled).toBe(false);

    await act(async () => {
      await result.current.runStage('ansible', 'syntax-check');
    });
    expect(stageStatus(result, 'ansible', 'syntax-check')).toBe('success');
    expect(result.current.tracks.ansible.eligibility.lint.enabled).toBe(true);
    expect(result.current.tracks.ansible.eligibility.check.enabled).toBe(false);

    await act(async () => {
      await result.current.runStage('ansible', 'lint');
    });
    await act(async () => {
      await result.current.runStage('ansible', 'check');
    });
    expect(result.current.tracks.ansible.eligibility.deploy.enabled).toBe(true);
  });

  it('stops the sequential pipeline at the first failing stage (:475 parity)', async () => {
    const harness = buildFetch((url) =>
      url.endsWith('/init')
        ? jsonOk(INIT_OK)
        : url.endsWith('/validate')
        ? jsonOk(VALIDATE_BROKEN)
        : defaultResponder(url)
    );
    vi.stubGlobal('fetch', harness.responder);
    const { result } = renderRuns();

    await act(async () => {
      await result.current.runAll('opentofu');
    });

    expect(stageStatus(result, 'opentofu', 'format')).toBe('success');
    expect(stageStatus(result, 'opentofu', 'init')).toBe('success');
    expect(stageStatus(result, 'opentofu', 'validate')).toBe('failed');
    expect(stageStatus(result, 'opentofu', 'plan')).toBe('idle');
    expect(stageStatus(result, 'opentofu', 'apply')).toBe('idle');
    const pipelineLog = logs.find((entry) => entry.stage === 'tofu_pipeline');
    expect(pipelineLog?.status).toBe('error');
    expect(pipelineLog?.message).toContain('Pipeline stopped at Validate');
    // The chain never reached the plan endpoint.
    expect(fetchHarness.posts.some((call) => call.url.endsWith('/plan'))).toBe(false);
  });

  it('returns stages to idle when the run is cancelled (:439 parity)', async () => {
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
    const { result } = renderRuns();

    let pending: Promise<boolean> | undefined;
    act(() => {
      pending = result.current.runStage('opentofu', 'format');
    });
    await waitFor(() => expect(stageStatus(result, 'opentofu', 'format')).toBe('running'));

    act(() => {
      result.current.cancel();
    });
    await act(async () => {
      await pending;
    });

    expect(stageStatus(result, 'opentofu', 'format')).toBe('idle');
    expect(result.current.tofu.isExecuting).toBe(false);
  });

  it('keeps every stage gated when no session is connected (:500 parity)', async () => {
    const { result } = renderRuns({ sessionId: null, cmTool: 'ansible' });

    expect(result.current.tracks.opentofu.eligibility.format.enabled).toBe(false);
    expect(result.current.tracks.opentofu.eligibility.format.reason).toBe(
      'No workspace session connected'
    );
    expect(result.current.tracks.ansible.eligibility['syntax-check'].enabled).toBe(false);
    expect(result.current.tracks.ansible.eligibility['syntax-check'].reason).toBe(
      'No workspace session connected'
    );

    await act(async () => {
      await result.current.runStage('opentofu', 'format');
    });
    await act(async () => {
      await result.current.runStage('ansible', 'syntax-check');
    });
    expect(fetchHarness.posts).toHaveLength(0);
  });

  it('refuses the unavailable chef test stage client-side — honest, never fake (:chef)', async () => {
    const { result } = renderRuns({ cmTool: 'chef' });

    const gate = result.current.tracks.chef.eligibility.test;
    expect(gate.enabled).toBe(false);
    expect(gate.reason).toBe(CHEF_TEST_NOTE);

    await act(async () => {
      await result.current.runStage('chef', 'test');
    });

    // Never touches the network, never transitions to running/success.
    expect(fetchHarness.posts.some((call) => call.url.includes('/api/cm/'))).toBe(false);
    expect(stageStatus(result, 'chef', 'test')).not.toBe('running');
    expect(stageStatus(result, 'chef', 'test')).not.toBe('success');
    expect(stageStatus(result, 'chef', 'test')).toBe('idle');
    expect(logs.some((entry) => entry.message === CHEF_TEST_NOTE)).toBe(true);
  });

  it('converge is reachable without the unavailable test stage', async () => {
    const { result } = renderRuns({ cmTool: 'chef' });

    await act(async () => {
      await result.current.runStage('chef', 'cookstyle');
    });
    expect(stageStatus(result, 'chef', 'cookstyle')).toBe('success');
    // test stays permanently locked; converge unlocks off cookstyle alone.
    expect(result.current.tracks.chef.eligibility.test.enabled).toBe(false);
    expect(result.current.tracks.chef.eligibility.converge.enabled).toBe(true);
  });

  it('degrades the WS mirror silently — REST keeps working (:516 parity)', async () => {
    delete (globalThis as { WebSocket?: unknown }).WebSocket;
    const { result } = renderRuns();

    await act(async () => {
      await result.current.runStage('opentofu', 'format');
    });

    expect(stageStatus(result, 'opentofu', 'format')).toBe('success');
    expect(result.current.tofu.wsMirrored).toBe(false);
  });

  it('inactive CM tools are not live — every stage locked', () => {
    const { result } = renderRuns({ cmTool: 'none' });
    expect(result.current.tracks.ansible.stages.every((s) => s.status === 'idle')).toBe(true);
    for (const stage of result.current.tracks.ansible.stages) {
      expect(result.current.tracks.ansible.eligibility[stage.id].enabled).toBe(false);
    }
    for (const stage of result.current.tracks.puppet.stages) {
      expect(result.current.tracks.puppet.eligibility[stage.id].enabled).toBe(false);
    }
  });
});
