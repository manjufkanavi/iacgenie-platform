// SPDX-License-Identifier: MPL-2.0
/**
 * T8 — stageFixService transport contract.
 *
 * NOTE on crypto: jsdom under Node 22 exposes globalThis.crypto.subtle; if a
 * future jsdom drops it we stub it from node:crypto's webcrypto (guarded below)
 * so computeContentSha256 stays testable everywhere.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createHash, webcrypto } from 'node:crypto';

import {
  STAGE_FIX_ATTEMPT_CAP_EXCEEDED,
  STAGE_FIX_STALE_CONTEXT,
  StageFixError,
  computeContentSha256,
  requestStageFix,
} from '../services/stageFixService';

// jsdom sometimes lacks crypto.subtle — bridge to Node's webcrypto when so.
if (!globalThis.crypto?.subtle) {
  Object.defineProperty(globalThis, 'crypto', {
    value: webcrypto,
    writable: true,
    configurable: true,
  });
}

const TOKEN = 'test.jwt.token';

interface FetchCall {
  url: string;
  init: RequestInit | undefined;
}

const jsonResponse = (status: number, body: unknown): Response =>
  ({
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    json: () => Promise.resolve(body),
    text: () => Promise.resolve(JSON.stringify(body)),
  }) as unknown as Response;

const stubFetchWith = (responder: (call: FetchCall) => Response): FetchCall[] => {
  const calls: FetchCall[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn((input: unknown, init?: RequestInit) => {
      const call = { url: String(input), init };
      calls.push(call);
      return Promise.resolve(responder(call));
    })
  );
  return calls;
};

const PROPOSAL_BODY = {
  proposal_id: 'sf-1',
  hunks: [{ file: 'main.tf', hunk_text: '@@ -1 +1 @@\n-a\n+b', base_sha: 'abc' }],
  attempt: 1,
  max_attempts: 3,
};

describe('requestStageFix', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', TOKEN);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('POSTs /api/tofu/{sid}/stage-fixes with bearer + JSON body and parses the proposal', async () => {
    const calls = stubFetchWith(() => jsonResponse(200, PROPOSAL_BODY));
    const controller = new AbortController();
    const proposal = await requestStageFix({
      sessionId: 'sess/1',
      tool: 'opentofu',
      stage: 'validate',
      errorLog: 'main.tf:3 error',
      filePath: 'main.tf',
      contentSha256: 'deadbeef',
      attempt: 2,
      signal: controller.signal,
    });

    expect(calls).toHaveLength(1);
    const call = calls[0]!;
    // Session id is URL-encoded (slashes included).
    expect(call.url).toContain('/api/tofu/sess%2F1/stage-fixes');
    expect(call.init?.method).toBe('POST');
    const headers = call.init?.headers as Record<string, string>;
    expect(headers['Content-Type']).toBe('application/json');
    expect(headers.Authorization).toBe(`Bearer ${TOKEN}`);
    expect(JSON.parse(String(call.init?.body))).toEqual({
      tool: 'opentofu',
      stage: 'validate',
      error_log: 'main.tf:3 error',
      file_path: 'main.tf',
      content_sha256: 'deadbeef',
      attempt: 2,
    });
    expect(call.init?.signal).toBe(controller.signal);
    expect(proposal).toEqual({
      proposal_id: 'sf-1',
      hunks: [{ file: 'main.tf', hunk_text: '@@ -1 +1 @@\n-a\n+b', base_sha: 'abc' }],
      attempt: 1,
      max_attempts: 3,
    });
  });

  it('omits the Authorization header when no token exists', async () => {
    localStorage.clear();
    const calls = stubFetchWith(() => jsonResponse(200, PROPOSAL_BODY));
    await requestStageFix({
      sessionId: 'sess-1',
      tool: 'ansible',
      stage: 'lint',
      errorLog: 'x',
      filePath: 'site.yml',
      contentSha256: 'aa',
      attempt: 1,
    });
    const headers = calls[0]!.init?.headers as Record<string, string>;
    expect(headers.Authorization).toBeUndefined();
  });

  it('409 STAGE_FIX_STALE_CONTEXT surfaces as StageFixError with code + server wording', async () => {
    stubFetchWith(() =>
      jsonResponse(409, { detail: { code: STAGE_FIX_STALE_CONTEXT, message: 'content sha mismatch' } })
    );
    const err = await requestStageFix({
      sessionId: 'sess-1',
      tool: 'opentofu',
      stage: 'validate',
      errorLog: 'x',
      filePath: 'main.tf',
      contentSha256: 'aa',
      attempt: 1,
    }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(StageFixError);
    expect((err as StageFixError).status).toBe(409);
    expect((err as StageFixError).code).toBe(STAGE_FIX_STALE_CONTEXT);
    expect((err as StageFixError).message).toBe('content sha mismatch');
  });

  it('409 STAGE_FIX_ATTEMPT_CAP_EXCEEDED parses flat {code}/{message} bodies too', async () => {
    stubFetchWith(() =>
      jsonResponse(409, { code: STAGE_FIX_ATTEMPT_CAP_EXCEEDED, message: 'attempt cap reached' })
    );
    const err = (await requestStageFix({
      sessionId: 'sess-1',
      tool: 'opentofu',
      stage: 'plan',
      errorLog: 'x',
      filePath: 'main.tf',
      contentSha256: 'aa',
      attempt: 4,
    }).catch((e: unknown) => e)) as StageFixError;
    expect(err).toBeInstanceOf(StageFixError);
    expect(err.status).toBe(409);
    expect(err.code).toBe(STAGE_FIX_ATTEMPT_CAP_EXCEEDED);
    expect(err.message).toBe('attempt cap reached');
  });

  it('502 malformed model output throws with the server message verbatim', async () => {
    stubFetchWith(() => jsonResponse(502, { detail: { message: 'model produced unparseable patch' } }));
    const err = (await requestStageFix({
      sessionId: 'sess-1',
      tool: 'opentofu',
      stage: 'validate',
      errorLog: 'x',
      filePath: 'main.tf',
      contentSha256: 'aa',
      attempt: 1,
    }).catch((e: unknown) => e)) as StageFixError;
    expect(err).toBeInstanceOf(StageFixError);
    expect(err.status).toBe(502);
    expect(err.message).toBe('model produced unparseable patch');
    expect(err.code).toBeNull();
  });
});

describe('computeContentSha256', () => {
  it('produces the SHA-256 hex digest of the UTF-8 bytes (64 chars)', async () => {
    const content = 'resource "aws_s3_bucket" "b" {}\n';
    const expected = createHash('sha256').update(content, 'utf8').digest('hex');
    const actual = await computeContentSha256(content);
    expect(actual).toHaveLength(64);
    expect(actual).toMatch(/^[0-9a-f]{64}$/);
    expect(actual).toBe(expected);
  });
});
