// SPDX-License-Identifier: MPL-2.0
/**
 * Proactive JWT lifecycle guard (services/tokenRefresh.ts) + the consistent
 * write path (localAuthService.applyRefreshedToken).
 *
 * Root cause under test: the access-token TTL is 15 minutes and the backend
 * refresh endpoint REFUSES expired tokens, while apiClient only refreshed
 * reactively (after a 401) — sessions longer than the TTL got hard-logged-out
 * mid-generation exactly when the user pressed Approve. These pins prove the
 * proactive path: refresh BEFORE expiry, persist consistently, never fatal.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const svcMocks = vi.hoisted(() => ({
  getAuthToken: vi.fn((): string | null => null),
  applyRefreshedToken: vi.fn(),
}));

vi.mock('../localAuthService', () => ({
  localAuthService: svcMocks,
}));

import {
  decodeJwtExp,
  ensureFreshToken,
  REFRESH_GRACE_MS,
} from '../services/tokenRefresh';

/** Fabricate a structurally-valid JWT with the given `exp` (epoch seconds). */
const makeJwt = (expSec: number): string => {
  const header = btoa(JSON.stringify({ alg: 'HS256', typ: 'JWT' }));
  const payload = btoa(JSON.stringify({ sub: 'user-1', email: 'a@b.c', exp: expSec }));
  return `${header}.${payload}.signature`;
};

const mockFetchOk = (newToken: string) =>
  vi.fn(async () => ({
    ok: true,
    status: 200,
    json: async () => ({ success: true, data: { token: newToken, expiresIn: 900 } }),
  })) as unknown as typeof fetch;

const mockFetchRejected = (status: number) =>
  vi.fn(async () => ({
    ok: false,
    status,
    json: async () => ({ error: { message: 'expired' } }),
  })) as unknown as typeof fetch;

beforeEach(() => {
  localStorage.clear();
  svcMocks.getAuthToken.mockReset();
  svcMocks.applyRefreshedToken.mockReset();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('decodeJwtExp', () => {
  it('reads exp from a well-formed JWT', () => {
    const exp = Math.floor(Date.now() / 1000) + 600;
    expect(decodeJwtExp(makeJwt(exp))).toBe(exp);
  });

  it('returns null for junk / wrong segment count', () => {
    expect(decodeJwtExp('not-a-jwt')).toBeNull();
    expect(decodeJwtExp('a.b')).toBeNull();
    expect(decodeJwtExp('aaa.!!!bbb.ccc')).toBeNull();
  });
});

describe('ensureFreshToken', () => {
  it('no-ops (no fetch) when the token is comfortably valid', async () => {
    svcMocks.getAuthToken.mockReturnValue(makeJwt(Math.floor(Date.now() / 1000) + 3600));
    const fetchMock = mockFetchOk('SHOULD_NOT_BE_USED');
    vi.stubGlobal('fetch', fetchMock);

    await ensureFreshToken();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(svcMocks.applyRefreshedToken).not.toHaveBeenCalled();
  });

  it('no-ops when there is no token at all', async () => {
    svcMocks.getAuthToken.mockReturnValue(null);
    const fetchMock = mockFetchOk('X');
    vi.stubGlobal('fetch', fetchMock);
    await expect(ensureFreshToken()).resolves.toBeUndefined();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('refreshes a near-expiry token and persists through the service', async () => {
    const soon = makeJwt(Math.floor(Date.now() / 1000) + 30); // 30s left < grace
    svcMocks.getAuthToken.mockReturnValue(soon);
    const fresh = makeJwt(Math.floor(Date.now() / 1000) + 900);
    const fetchMock = mockFetchOk(fresh);
    vi.stubGlobal('fetch', fetchMock);

    await ensureFreshToken();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = (fetchMock as unknown as ReturnType<typeof vi.fn>).mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/api/auth/token/refresh');
    expect(JSON.parse(String(init.body))).toEqual({ token: soon });
    expect(svcMocks.applyRefreshedToken).toHaveBeenCalledWith(fresh);
  });

  it('is NEVER fatal: a rejected refresh persists nothing and throws nothing', async () => {
    svcMocks.getAuthToken.mockReturnValue(makeJwt(Math.floor(Date.now() / 1000) + 30));
    vi.stubGlobal('fetch', mockFetchRejected(401));

    await expect(ensureFreshToken()).resolves.toBeUndefined();
    expect(svcMocks.applyRefreshedToken).not.toHaveBeenCalled();
  });

  it('is NEVER fatal: a network explosion persists nothing and throws nothing', async () => {
    svcMocks.getAuthToken.mockReturnValue(makeJwt(Math.floor(Date.now() / 1000) + 30));
    vi.stubGlobal('fetch', vi.fn(async () => {
      throw new Error('network down');
    }) as unknown as typeof fetch);

    await expect(ensureFreshToken()).resolves.toBeUndefined();
    expect(svcMocks.applyRefreshedToken).not.toHaveBeenCalled();
  });

  it('dedupes concurrent callers into ONE refresh request', async () => {
    svcMocks.getAuthToken.mockReturnValue(makeJwt(Math.floor(Date.now() / 1000) + 30));
    const fetchMock = mockFetchOk(makeJwt(Math.floor(Date.now() / 1000) + 900));
    vi.stubGlobal('fetch', fetchMock);

    await Promise.all([ensureFreshToken(), ensureFreshToken(), ensureFreshToken()]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(svcMocks.applyRefreshedToken).toHaveBeenCalledTimes(1);
  });
});

describe('grace window sanity', () => {
  it('grace is two minutes (must stay below any plausible polling cadence)', () => {
    expect(REFRESH_GRACE_MS).toBe(120_000);
  });
});