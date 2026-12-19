// SPDX-License-Identifier: MPL-2.0
/**
 * Proactive JWT lifecycle guard (root-cause fix for "approve sometimes does
 * nothing"): the access-token TTL is 15 minutes (backend
 * JWT_DEFAULT_EXPIRATION=900) and POST /api/auth/token/refresh REFUSES
 * already-expired tokens (TOKEN_EXPIRED). apiClient only refreshed
 * REACTIVELY (after a 401), so any session longer than the TTL — clarify
 * Q&A + diagram rendering routinely are — hit a hard 401 whose refresh was
 * doomed, clearing auth mid-flow exactly when the user pressed Approve.
 * This module refreshes PROACTIVELY while the token is still valid (the
 * endpoint's documented use case).
 *
 * Rules:
 *  - decode `exp` client-side (base64url payload, no crypto);
 *  - refresh when < REFRESH_GRACE_MS remain;
 *  - persistence goes through localAuthService.applyRefreshedToken so the
 *    internal cache, the bare storage key and the persisted zustand blob
 *    stay consistent for every consumer (apiClient headers, WS hook,
 *    page reloads);
 *  - NEVER throw and NEVER clear storage on failure — the reactive 401
 *    refresh/retry in apiClient stays the last resort;
 *  - concurrent callers share ONE in-flight refresh promise.
 */
import { API_BASE } from '../apiBase';
import { localAuthService } from '../localAuthService';

export const REFRESH_GRACE_MS = 120_000; // refresh at T-2min

/** Decode the JWT `exp` (epoch seconds) or null when undecodable. */
export const decodeJwtExp = (token: string): number | null => {
  try {
    const parts = token.split('.');
    if (parts.length !== 3) return null;
    const pad = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    const json = JSON.parse(atob(pad));
    const exp = json?.exp;
    return typeof exp === 'number' && Number.isFinite(exp) ? exp : null;
  } catch {
    return null;
  }
};

let inFlight: Promise<void> | null = null;

/**
 * Refresh the stored token when it is close to expiry. Safe to call on every
 * request: no-op when the token is absent, undecodable, or comfortably valid.
 *
 * Concurrency note: the promise MUST be assigned AFTER the async function is
 * kicked off, and cleared via a guarded .finally microtask. An earlier shape
 * (`inFlight = (async () => { ... finally { inFlight = null } })()`) deadlocks
 * on the synchronous early-return paths: the IIFE completes BEFORE the outer
 * assignment runs, so the resolved promise sticks in `inFlight` forever and
 * every later call silently no-ops.
 */
export const ensureFreshToken = (): Promise<void> => {
  if (inFlight) return inFlight;
  const run = (async () => {
    try {
      const token = localAuthService.getAuthToken();
      if (!token) return;
      const exp = decodeJwtExp(token);
      if (exp === null) return; // undecodable — leave lifecycle to the 401 path
      const remainingMs = exp * 1000 - Date.now();
      if (remainingMs > REFRESH_GRACE_MS) return; // comfortably valid
      const res = await fetch(`${API_BASE}/api/auth/token/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token }),
      });
      if (!res.ok) {
        console.warn('[tokenRefresh] proactive refresh rejected:', res.status);
        return;
      }
      const data = await res.json().catch(() => null);
      const fresh = data?.data?.token || data?.token;
      if (typeof fresh === 'string' && fresh.length > 0) {
        localAuthService.applyRefreshedToken(fresh);
      }
    } catch (err) {
      // NEVER fatal: the reactive 401 refresh/retry remains the last resort.
      console.warn('[tokenRefresh] proactive refresh failed:', err);
    }
  })();
  inFlight = run;
  void run.finally(() => {
    if (inFlight === run) inFlight = null;
  });
  return run;
};

export default { ensureFreshToken, decodeJwtExp, REFRESH_GRACE_MS };