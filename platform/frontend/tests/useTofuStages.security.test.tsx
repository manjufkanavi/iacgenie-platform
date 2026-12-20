// SPDX-License-Identifier: MPL-2.0
/**
 * P2b \u2014 the 'security' stage of useTofuStages: gate placement, verdict-driven
 * outcomes (pass/skip/fail), the no-upload request contract and verdict-aware
 * refresh seeding. Follows the renderHook patterns of tests/useCountUp.test.tsx.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { computeEligibility, useTofuStages } from '../hooks/useTofuStages';
import type { TofuStageLogEntry, TofuUiStageId } from '../hooks/useTofuStages';

const SID = 'sess-sec-1';
const TOKEN = 'test-token';

// ---------------------------------------------------------------------------
// Fake transport
// ---------------------------------------------------------------------------

const jsonOk = (obj: unknown, status = 200): Promise<Response> =>
  Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    headers: { get: () => null },
    json: () => Promise.resolve(obj),
    text: () => Promise.resolve(JSON.stringify(obj)),
  }) as unknown as Promise<Response>;

const stageOk = (stage: string) => ({
  attempt: 1,
  stage,
  exit_code: 0,
  ok: true,
  duration_ms: 5,
  stdout_tail: '',
  stderr_tail: '',
  diagnostics: [],
  artifacts: {},
  session_id: SID,
  files_saved: 0,
});

/** Backend SecurityOutcome.to_dict() shape \u2014 note: NO `ok` field. */
const securityBody = (overrides: Record<string, unknown> = {}): Record<string, unknown> => ({
  stage: 'security',
  verdict: 'pass',
  findings: [],
  severity_counts: {},
  meta: {},
  warnings: [],
  reasons: [],
  session_id: SID,
  blocking: false,
  ...overrides,
});

interface PostRecord {
  url: string;
  body: Record<string, unknown>;
}

describe('useTofuStages \u2014 security stage (P2b)', () => {
  let logs: TofuStageLogEntry[];
  let posts: PostRecord[];
  let nextSecurityBody: Record<string, unknown>;
  let lastStage: unknown;

  const responder = (url: string, init?: RequestInit): Promise<Response> => {
    if (url.endsWith('/status')) {
      return jsonOk({
        session_id: SID,
        workspace_exists: true,
        file_count: 1,
        files: ['main.tf'],
        last_stage: lastStage,
        runner: { workspace_root: '/workspace/sandboxes', max_concurrency: 4 },
      });
    }
    if ((init?.method || 'GET').toUpperCase() === 'POST') {
      let parsed: Record<string, unknown> = {};
      try {
        parsed = JSON.parse(typeof init?.body === 'string' ? init.body : '{}') as Record<string, unknown>;
      } catch {
        parsed = {};
      }
      posts.push({ url, body: parsed });
    }
    if (url.endsWith('/security')) return jsonOk(nextSecurityBody);
    const suffix = url.split('/').pop() || '';
    return jsonOk(stageOk(suffix));
  };

  const renderTofu = () =>
    renderHook(() =>
      useTofuStages({
        sessionId: SID,
        getFiles: () => [{ path: 'main.tf', content: 'resource "null_resource" "one" {}\n' }],
        onLog: (entry) => {
          logs.push(entry);
        },
      })
    );

  /** Walk the prerequisite chain up to (but excluding) the security stage. */
  const runThroughValidate = async (hook: ReturnType<typeof renderTofu>) => {
    for (const stage of ['format', 'init', 'validate'] as TofuUiStageId[]) {
      await act(async () => {
        const ok = await hook.result.current.runStage(stage);
        expect(ok).toBe(true);
      });
    }
  };

  const runSecurity = async (hook: ReturnType<typeof renderTofu>) => {
    let ok = false;
    await act(async () => {
      ok = await hook.result.current.runStage('security');
    });
    return ok;
  };

  const statusOf = (hook: ReturnType<typeof renderTofu>, id: TofuUiStageId): string | undefined =>
    hook.result.current.stages.find((stage) => stage.id === id)?.status;

  beforeEach(() => {
    localStorage.setItem('iacgenie_token', TOKEN);
    logs = [];
    posts = [];
    nextSecurityBody = securityBody();
    lastStage = null;
    vi.stubGlobal('WebSocket', undefined);
    vi.stubGlobal('fetch', vi.fn(responder));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('renders six stages with Security between Validate and Plan', () => {
    const hook = renderTofu();
    expect(hook.result.current.stages.map((stage) => stage.id)).toEqual([
      'format',
      'init',
      'validate',
      'security',
      'plan',
      'apply',
    ]);
    expect(hook.result.current.stages.map((stage) => stage.label)).toEqual([
      'Format',
      'Init',
      'Validate',
      'Security',
      'Plan',
      'Apply',
    ]);
  });

  it('gates Plan on the security outcome (pure computeEligibility)', () => {
    const running = new Set<TofuUiStageId>();

    const withoutSecurity = computeEligibility({ validate: 'success' }, running, true, true);
    expect(withoutSecurity.plan.enabled).toBe(false);
    expect(withoutSecurity.plan.reason).toMatch(/Security/);

    const withSecurity = computeEligibility({ validate: 'success', security: 'success' }, running, true, true);
    expect(withSecurity.plan.enabled).toBe(true);

    const failedSecurity = computeEligibility(
      { validate: 'success', security: 'failed' },
      running,
      true,
      true
    );
    expect(failedSecurity.plan.enabled).toBe(false);
  });

  it('verdict pass records the outcome, unlocks Plan and uploads no files', async () => {
    nextSecurityBody = securityBody({
      verdict: 'pass',
      findings: [
        {
          scanner: 'checkov',
          check_id: 'CKV_AWS_20',
          severity: 'HIGH',
          file: 'main.tf',
          line: 12,
          message: 'S3 bucket does not have server-side encryption configured',
        },
      ],
      severity_counts: { HIGH: 1 },
    });
    const hook = renderTofu();
    await runThroughValidate(hook);
    expect(hook.result.current.eligibility.security.enabled).toBe(true);
    expect(hook.result.current.eligibility.plan.enabled).toBe(false);

    const ok = await runSecurity(hook);

    expect(ok).toBe(true);
    expect(hook.result.current.securityOutcome?.verdict).toBe('pass');
    expect(hook.result.current.securityOutcome?.findings).toHaveLength(1);
    expect(statusOf(hook, 'security')).toBe('success');
    expect(hook.result.current.eligibility.plan.enabled).toBe(true);

    // The endpoint contract: right URL, no `files` key in the body.
    const securityPosts = posts.filter((post) => post.url.endsWith(`/api/tofu/${SID}/security`));
    expect(securityPosts).toHaveLength(1);
    expect(securityPosts[0].url).toContain(`/api/tofu/${SID}/`);
    expect(Object.prototype.hasOwnProperty.call(securityPosts[0].body, 'files')).toBe(false);
    expect(securityPosts[0].body.attempt).toBe(1);
  });

  it("verdict skip passes with a warning log and still unlocks Plan", async () => {
    nextSecurityBody = securityBody({
      verdict: 'skip',
      findings: [],
      warning: 'Security scan skipped - scanner unavailable',
    });
    const hook = renderTofu();
    await runThroughValidate(hook);

    const ok = await runSecurity(hook);

    expect(ok).toBe(true);
    expect(hook.result.current.securityOutcome?.verdict).toBe('skip');
    expect(hook.result.current.securityOutcome?.warning).toBe(
      'Security scan skipped - scanner unavailable'
    );
    expect(
      logs.some((entry) => entry.message.includes('Security scan skipped - scanner unavailable'))
    ).toBe(true);
    expect(statusOf(hook, 'security')).toBe('success');
    expect(hook.result.current.eligibility.plan.enabled).toBe(true);
  });

  it('verdict fail marks the stage failed and keeps Plan locked', async () => {
    nextSecurityBody = securityBody({
      verdict: 'fail',
      blocking: true,
      severity_counts: { HIGH: 1 },
      findings: [
        {
          scanner: 'trivy',
          check_id: 'AWS-0026',
          severity: 'HIGH',
          file: 'iam.tf',
          line: 4,
          message: 'IAM policy allows wildcard action',
        },
      ],
    });
    const hook = renderTofu();
    await runThroughValidate(hook);

    const ok = await runSecurity(hook);

    expect(ok).toBe(false);
    expect(hook.result.current.securityOutcome?.verdict).toBe('fail');
    expect(statusOf(hook, 'security')).toBe('failed');
    expect(hook.result.current.eligibility.plan.enabled).toBe(false);
    expect(logs.some((entry) => entry.status === 'error' && entry.message.includes('security scan failed'))).toBe(true);
  });

  it('refresh() seeds a failing security verdict as blocked (fail-closed)', async () => {
    lastStage = { stage: 'security', verdict: 'fail', findings: [], blocking: true };
    const hook = renderTofu();

    await waitFor(() =>
      expect(hook.result.current.eligibility.plan.reason).toMatch(/Security/)
    );
    expect(hook.result.current.eligibility.plan.enabled).toBe(false);
  });

  it('refresh() seeds a skip verdict as success and unlocks Plan', async () => {
    lastStage = { stage: 'security', verdict: 'skip', warning: 'Security scan skipped' };
    const hook = renderTofu();

    await waitFor(() => expect(hook.result.current.eligibility.plan.enabled).toBe(true));
  });
});
