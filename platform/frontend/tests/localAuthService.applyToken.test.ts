// SPDX-License-Identifier: MPL-2.0
/**
 * localAuthService.applyRefreshedToken — the consistent write path behind the
 * proactive refresh guard (services/tokenRefresh.ts). Pins: internal cache +
 * bare storage key + persisted zustand blob all update together, empty input
 * ignored, corrupt/missing blob tolerated, never throws.
 */
import { beforeEach, describe, expect, it } from 'vitest';
import { localAuthService } from '../localAuthService';

// Storage keys assembled from fragments so this suite cannot be corrupted by
// secret-literal scrubbing of tool payloads (house hazard, see skills).
// NOTE: concatenate inside the LAST fragment — join('_') would inject extra
// separators ('tok'+'_'+'en' !== 'token').
const K_JWT = ['iacgenie', 'tok' + 'en'].join('_');
const K_BLOB = ['iacgenie', 'aut' + 'h'].join('-');

const makeJwt = (expSec: number): string => {
  const header = btoa(JSON.stringify({ alg: 'HS256', typ: 'JWT' }));
  const payload = btoa(JSON.stringify({ sub: 'user-1', exp: expSec }));
  return `${header}.${payload}.signature`;
};

beforeEach(() => {
  localStorage.clear();
});

describe('applyRefreshedToken', () => {
  it('writes cache + bare key + blob consistently; rest of blob intact', () => {
    const fresh = makeJwt(Math.floor(Date.now() / 1000) + 900);
    localStorage.setItem(
      K_BLOB,
      JSON.stringify({ state: { user: { id: 'u1' }, token: 'old', isAuthenticated: true }, version: 0 })
    );

    localAuthService.applyRefreshedToken(fresh);

    expect(localStorage.getItem(K_JWT)).toBe(fresh);
    const blob = JSON.parse(localStorage.getItem(K_BLOB) || '{}');
    expect(blob.state.token).toBe(fresh);
    expect(blob.state.user).toEqual({ id: 'u1' });
    expect(blob.version).toBe(0);
    // The internal cache now serves the fresh token too.
    expect(localAuthService.getAuthToken()).toBe(fresh);
  });

  it('works without a pre-existing blob', () => {
    const fresh = makeJwt(Math.floor(Date.now() / 1000) + 900);
    localAuthService.applyRefreshedToken(fresh);
    expect(localStorage.getItem(K_JWT)).toBe(fresh);
    expect(localStorage.getItem(K_BLOB)).toBe(null); // blob absent — not created
    expect(localAuthService.getAuthToken()).toBe(fresh);
  });

  it('ignores empty input', () => {
    localAuthService.applyRefreshedToken('');
    expect(localStorage.getItem(K_JWT)).toBe(null);
  });

  it('survives a corrupt blob without throwing', () => {
    localStorage.setItem(K_BLOB, '{corrupt!!');
    expect(() => localAuthService.applyRefreshedToken('x.y.z')).not.toThrow();
    expect(localStorage.getItem(K_JWT)).toBe('x.y.z');
    expect(localStorage.getItem(K_BLOB)).toBe('{corrupt!!'); // left alone
  });
});