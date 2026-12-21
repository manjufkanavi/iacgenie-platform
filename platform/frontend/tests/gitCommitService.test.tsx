// SPDX-License-Identifier: MPL-2.0
/**
 * T5 — gitCommitService contract against the REAL backend shape
 * (platform/backend/routers/git.py: CommitCodeRequest / CommitResponse).
 *
 * Mirrors tests/remediationService.test.ts: `globalThis.fetch` is stubbed with
 * a recorder; we assert the URL, auth headers, JSON body keys the pydantic
 * model requires, that CommitResponse parses through unchanged, and that a
 * non-2xx answer surfaces the server's authored message/code instead of a
 * fabricated success.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../services/localAuthService', () => ({
  localAuthService: {
    getAuthToken: () => 'test-token',
    refreshToken: vi.fn(async () => null),
    clearStorage: vi.fn(),
  },
}));

import { commit } from '../services/gitCommitService';
import { ApiRequestError } from '../services/authHeaders';

interface RecordedCall {
  url: string;
  init: RequestInit | undefined;
}

let calls: RecordedCall[] = [];

const respond = (status: number, body: unknown): Response =>
  ({
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : `HTTP ${status}`,
    json: async () => body,
  }) as unknown as Response;

const installResponder = (handler: (call: RecordedCall) => Response) => {
  calls = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      const call: RecordedCall = { url, init };
      calls.push(call);
      return handler(call);
    }),
  );
};

const COMMIT_RESPONSE = {
  commit_id: 'cmt-1',
  commit_sha: 'abc1234def',
  branch: 'main',
  repo_url: 'https://example.com/repo.git',
  created_at: '2024-01-01T00:00:00+00:00',
};

describe('gitCommitService.commit', () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('POSTs to /api/git/commit with auth headers and the CommitCodeRequest body', async () => {
    installResponder(() => respond(200, COMMIT_RESPONSE));

    await commit('proj-7', {
      message: 'feat: add module',
      sessionId: 'sess-9',
      repoConfigId: 'repo-3',
      branch: 'develop',
      files: { 'main.tf': 'resource "null_resource" "x" {}' },
      idempotencyKey: 'idem-1',
    });

    expect(calls).toHaveLength(1);
    const call = calls[0];
    expect(call.url).toContain('/api/git/commit');
    expect(call.init?.method).toBe('POST');

    const headers = call.init?.headers as Record<string, string>;
    expect(headers.Authorization).toBe('Bearer test-token');
    expect(headers['Content-Type']).toBe('application/json');

    const body = JSON.parse(call.init?.body as string);
    expect(body).toMatchObject({
      session_id: 'sess-9',
      repo_config_id: 'repo-3',
      branch: 'develop',
      files: { 'main.tf': 'resource "null_resource" "x" {}' },
      commit_message: 'feat: add module',
      idempotency_key: 'idem-1',
    });
  });

  it('defaults session_id to projectId, branch to "main", and generates an idempotency key', async () => {
    installResponder(() => respond(200, COMMIT_RESPONSE));

    await commit('proj-7', { message: 'chore: tweak' });

    const body = JSON.parse(calls[0].init?.body as string);
    expect(body.session_id).toBe('proj-7');
    expect(body.branch).toBe('main');
    expect(body.files).toEqual({});
    expect(typeof body.idempotency_key).toBe('string');
    expect(body.idempotency_key.length).toBeGreaterThan(0);
  });

  it('parses the CommitResponse shape returned by the backend', async () => {
    installResponder(() => respond(200, COMMIT_RESPONSE));

    const result = await commit('proj-7', { message: 'docs: update' });

    expect(result).toEqual(COMMIT_RESPONSE);
    expect(result.commit_sha).toBe('abc1234def');
    expect(result.created_at).toBe('2024-01-01T00:00:00+00:00');
  });

  it('throws an honest ApiRequestError with the server message + code on failure', async () => {
    installResponder(() =>
      respond(500, {
        detail: {
          error: {
            message: 'Failed to commit code',
            type: 'commit_error',
            code: 'internal_error',
          },
        },
      }),
    );

    const promise = commit('proj-7', { message: 'boom' });
    await expect(promise).rejects.toBeInstanceOf(ApiRequestError);
    await expect(promise).rejects.toMatchObject({
      status: 500,
      code: 'internal_error',
      message: 'Failed to commit code',
    });
  });
});
