// SPDX-License-Identifier: MPL-2.0
/**
 * Card P2.2 \u2014 tofuPlanService envelope-aware reader (mocked global.fetch,
 * pattern cribbed from MonacoWorkspacePanel.tofuFlow.test.tsx).
 *
 *   * Legacy body  \u2192 response carries NO `review_mode`/`config_preview` keys;
 *     every field is identical to today's shape.
 *   * Composite envelope \u2192 plan/summary/sha/approval lifted from `infra_plan`;
 *     `approved` read from the BOTH-halves top-level bool; `config_preview`
 *     passed through for success AND honest-status fixtures.
 *   * `force` option appends `?force=1`.
 *   * Composite 409 object detail \u2192 TofuPlanError carries errorCode + reason.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  getTofuPlan,
  approveTofuPlan,
  TofuPlanError,
} from '../services/tofuPlanService';

const SID = 'p22-job-1';
const TOKEN = 'test.jwt.token';
const PLAN_SHA = 'a1b2c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef';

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
  inputs_digest: 'deadbeef',
  generated_at: '2026-12-08T16:04:11Z',
  sha256: 'ff' + '0'.repeat(62),
};

const HONEST_PREVIEW = {
  status: 'no_playbook',
  detail: "no generated ansible playbook found under 'webcfg'",
  tool: 'ansible',
  namespace: 'webcfg',
  sha256: 'ab' + '1'.repeat(62),
};

interface FakeCall { url: string; method: string; }

const jsonResponse = (status: number, body: unknown): Promise<Response> => {
  const text = JSON.stringify(body);
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    json: () => Promise.resolve(body),
    text: () => Promise.resolve(text),
  }) as unknown as Promise<Response>;
};

const installFetch = (handler: (url: string, method: string) => Response | Promise<Response>) => {
  const calls: FakeCall[] = [];
  const impl = vi.fn((input: unknown, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : String(input);
    const method = (init?.method || 'GET').toUpperCase();
    calls.push({ url, method });
    return handler(url, method);
  });
  vi.stubGlobal('fetch', impl);
  return calls;
};

beforeEach(() => {
  localStorage.setItem('iacgenie_token', TOKEN);
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('tofuPlanService \u2014 composite envelopes (P2.2)', () => {
  it('legacy bodies produce today\'s shape with NO new keys', async () => {
    installFetch(() =>
      jsonResponse(200, {
        session_id: SID,
        plan: PLAN_DOCUMENT,
        resource_summary: PLAN_DOCUMENT.resource_summary,
        plan_sha256: PLAN_SHA,
        approved: false,
        approval: null,
        artifacts: { plan_minio_key: null, tfplan_minio_key: null },
      })
    );

    const resp = await getTofuPlan(SID);
    expect('review_mode' in resp).toBe(false);
    expect('config_preview' in resp).toBe(false);
    expect(resp.plan?.resources).toHaveLength(1);
    expect(resp.resource_summary?.add).toBe(1);
    expect(resp.plan_sha256).toBe(PLAN_SHA);
    expect(resp.approved).toBe(false);
    expect(resp.approval).toBeNull();
  });

  it('composite envelope lifts infra fields and passes config_preview through', async () => {
    installFetch(() =>
      jsonResponse(200, {
        session_id: SID,
        review_mode: 'composite',
        infra_plan: {
          plan: PLAN_DOCUMENT,
          resource_summary: PLAN_DOCUMENT.resource_summary,
          plan_sha256: PLAN_SHA,
          approved: true, // infra half stamped...
          approval: { approved_by: 'tester', approved_at: '2026-12-08T16:04:11Z', comment: null },
          artifacts: { plan_minio_key: null, tfplan_minio_key: null },
        },
        config_preview: SUCCESS_PREVIEW,
        approved: false, // ...but the BOTH-halves bool is false.
        artifacts: { plan_minio_key: null, tfplan_minio_key: null },
      })
    );

    const resp = await getTofuPlan(SID);
    expect(resp.review_mode).toBe('composite');
    // Infra half lifted through the SAME normalisers.
    expect(resp.plan?.resources[0].address).toBe('aws_instance.web');
    expect(resp.resource_summary?.total).toBe(1);
    expect(resp.plan_sha256).toBe(PLAN_SHA);
    expect(resp.approval?.approved_by).toBe('tester');
    // Top-level `approved` is the both-halves bool, NOT the infra half.
    expect(resp.approved).toBe(false);
    // Success preview passed through with coerced fields.
    const preview = resp.config_preview;
    expect(preview && !('status' in preview)).toBe(true);
    if (preview && !('status' in preview)) {
      expect(preview.ok).toBe(true);
      expect(preview.exit_code).toBe(0);
      expect(preview.output_tail).toBe('playbook OK');
      expect(preview.targets).toEqual(['cfg-1']);
      expect(preview.fidelity).toBe('SIMULATED');
      expect(preview.sha256).toBe(SUCCESS_PREVIEW.sha256);
    }
  });

  // --- F4 (t_c0cca2d2): normaliseConfigPreview note pass-through --------------

  const envelopeWith = (preview: unknown) => ({
    session_id: SID,
    review_mode: 'composite',
    infra_plan: {
      plan: PLAN_DOCUMENT,
      resource_summary: PLAN_DOCUMENT.resource_summary,
      plan_sha256: PLAN_SHA,
      approved: false,
      approval: null,
      artifacts: { plan_minio_key: null, tfplan_minio_key: null },
    },
    config_preview: preview,
    approved: false,
    artifacts: { plan_minio_key: null, tfplan_minio_key: null },
  });

  it('success preview passes a non-blank note through VERBATIM', async () => {
    const note = 'Chef has no native noop: idempotency proof \u2014 not a simulated apply.';
    installFetch(() => jsonResponse(200, envelopeWith({ ...SUCCESS_PREVIEW, tool: 'chef', note })));

    const resp = await getTofuPlan(SID);
    const preview = resp.config_preview;
    expect(preview && !('status' in preview)).toBe(true);
    if (preview && !('status' in preview)) {
      expect(preview.note).toBe(note);
    }
  });

  it('success preview OMITS the note key when absent or blank', async () => {
    installFetch(() => jsonResponse(200, envelopeWith({ ...SUCCESS_PREVIEW, note: '   ' })));

    const resp = await getTofuPlan(SID);
    const preview = resp.config_preview;
    expect(preview && !('status' in preview)).toBe(true);
    if (preview && !('status' in preview)) {
      expect('note' in preview).toBe(false);
    }

    // Legacy/cached docs never carry the key at all.
    installFetch(() => jsonResponse(200, envelopeWith(SUCCESS_PREVIEW)));
    const legacy = (await getTofuPlan(SID)).config_preview;
    expect(legacy && !('status' in legacy) && 'note' in legacy).toBe(false);
  });

  it('honest-status previews keep status/detail VERBATIM (no ok/output_tail)', async () => {
    installFetch(() =>
      jsonResponse(200, {
        session_id: SID,
        review_mode: 'composite',
        infra_plan: {
          plan: null,
          resource_summary: null,
          plan_sha256: null,
          approved: false,
          approval: null,
          artifacts: {},
        },
        config_preview: HONEST_PREVIEW,
        approved: false,
        artifacts: {},
      })
    );

    const resp = await getTofuPlan(SID);
    const preview = resp.config_preview;
    expect(preview).not.toBeNull();
    if (preview && 'status' in preview) {
      expect(preview.status).toBe('no_playbook');
      expect(preview.detail).toBe(HONEST_PREVIEW.detail);
      expect(preview.namespace).toBe('webcfg');
    } else {
      throw new Error('honest preview must stay honest');
    }
    expect('ok' in (preview || {})).toBe(false);
  });

  it('force option appends ?force=1 to regenerate the preview', async () => {
    const calls = installFetch(() =>
      jsonResponse(200, {
        session_id: SID,
        plan: PLAN_DOCUMENT,
        resource_summary: PLAN_DOCUMENT.resource_summary,
        plan_sha256: PLAN_SHA,
        approved: false,
        approval: null,
        artifacts: {},
      })
    );

    await getTofuPlan(SID, { force: true });
    await getTofuPlan(SID);
    expect(calls[0].url).toContain('/plan?force=1');
    expect(calls[1].url).toContain('/plan');
    expect(calls[1].url).not.toContain('force=1');
  });

  it('composite 409 object detail surfaces errorCode + reason on TofuPlanError', async () => {
    installFetch((_url, method) =>
      method === 'POST'
        ? jsonResponse(409, {
            detail: {
              error_code: 'CONFIG_PREVIEW_REQUIRED',
              message: 'Composite session: a fresh CM dry-run preview must be reviewed.',
              reason: "preview status 'no_playbook'",
              config_preview: HONEST_PREVIEW,
            },
          })
        : jsonResponse(404, { detail: 'no plan' })
    );

    const err = await approveTofuPlan(SID).catch((caught: unknown) => caught);
    expect(err).toBeInstanceOf(TofuPlanError);
    const typed = err as TofuPlanError;
    expect(typed.status).toBe(409);
    expect(typed.errorCode).toBe('CONFIG_PREVIEW_REQUIRED');
    expect(typed.reason).toBe("preview status 'no_playbook'");
    // The message quotes the server sentence, NOT raw JSON.
    expect(typed.message).toContain('fresh CM dry-run preview');
    expect(typed.message).not.toContain('{');
  });

  it('string details behave exactly as before (no regression)', async () => {
    installFetch(() => jsonResponse(409, { detail: 'No plan to approve; run the plan stage first.' }));

    const err = await approveTofuPlan(SID).catch((caught: unknown) => caught);
    expect(err).toBeInstanceOf(TofuPlanError);
    expect((err as TofuPlanError).errorCode).toBeUndefined();
    expect((err as TofuPlanError).reason).toBeUndefined();
    expect((err as TofuPlanError).message).toContain('No plan to approve');
  });

  it('composite approve result passes through the additive fields', async () => {
    installFetch(() =>
      jsonResponse(200, {
        session_id: SID,
        approved: true,
        plan_sha256: PLAN_SHA,
        approval: { approved_by: 'tester', approved_at: '2026-12-08T16:04:11Z', comment: null },
        config_preview_sha256: SUCCESS_PREVIEW.sha256,
        composite: true,
      })
    );

    const result = await approveTofuPlan(SID);
    expect(result.composite).toBe(true);
    expect(result.config_preview_sha256).toBe(SUCCESS_PREVIEW.sha256);
  });
});
