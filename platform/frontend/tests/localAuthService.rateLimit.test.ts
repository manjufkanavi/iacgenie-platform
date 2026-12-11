// SPDX-License-Identifier: MPL-2.0
/**
 * U0.2 / P0-5 - localAuthService honest 429 handling.
 *
 * The middleware answers auth-endpoint throttling with a FLAT 429 body
 * ({error, message, retry_after, reset_time}). Before U0.2 the service threw a
 * plain Error and discarded `retry_after`, so the sign-in page could never
 * render a countdown. Asserted here:
 *   - a 429 carrying retry info rejects with RateLimitError(retryAfterSeconds=N);
 *   - a 429 WITHOUT body/header retry info still rejects with RateLimitError
 *     (retryAfterSeconds=0) and the honest generic sentence;
 *   - non-429 failures (401) STILL go through the outer-catch handleAuthError
 *     re-wrap into a plain Error - RateLimitError never leaks for them.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { localAuthService, RateLimitError } from '../services/localAuthService';

const double = (
  status: number,
  body: unknown,
  headers?: { get: (name: string) => string | null },
): Response =>
  ({
    ok: false,
    status,
    statusText: status === 429 ? 'Too Many Requests' : 'Unauthorized',
    json: async () => body,
    headers,
  }) as unknown as Response;

describe('localAuthService rate limiting (U0.2)', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('throws RateLimitError with retryAfterSeconds from a 429 body', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        double(429, {
          error: 'Rate limit exceeded',
          message: 'Too many attempts \u2014 try again in 120s',
          retry_after: 120,
          reset_time: 0,
        }, { get: (h: string) => (h === 'Retry-After' ? '120' : null) }),
      ),
    );

    const err = await localAuthService
      .login({ email: 'a@x.com', password: 'pw' })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(RateLimitError);
    expect(err).toMatchObject({ name: 'RateLimitError', retryAfterSeconds: 120 });
    expect((err as Error).message).toBe('Too many attempts \u2014 try again in 120s');
  });

  it('falls back to Retry-After header, then to a zero-second honest message', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        double(429, { message: 'Too many requests' }, { get: () => null }),
      ),
    );

    const err = await localAuthService
      .login({ email: 'a@x.com', password: 'pw' })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(RateLimitError);
    expect((err as RateLimitError).retryAfterSeconds).toBe(0);
    expect((err as Error).message).toBe('Too many attempts. Please try again later');
  });

  it('keeps the plain-Error re-wrap for non-429 failures (401 regression)', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        double(401, {
          error: { code: 'INVALID_CREDENTIALS', message: 'Invalid credentials' },
        }),
      ),
    );

    const err = await localAuthService
      .login({ email: 'a@x.com', password: 'pw' })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(Error);
    expect(err).not.toBeInstanceOf(RateLimitError);
    // handleAuthError maps INVALID_CREDENTIALS to the friendly sentence.
    expect((err as Error).message).toBe('Invalid email or password');
  });
});
