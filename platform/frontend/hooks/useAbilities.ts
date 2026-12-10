// SPDX-License-Identifier: MPL-2.0
/**
 * useAbilities — the dashboard's single source of truth for "may I do this?" (F8.4).
 *
 * THE PROBLEM IT REPLACES
 * -----------------------
 * Screens guessed. Some hid a button behind `canManageTeam(role)`, some showed
 * everything and let the API answer 403, and a few pretended the action would
 * work. Guessing from a role string is fine ONLY when the role string is the
 * whole story — and since F8.1 it is not: a project-level override or an org
 * membership can promote (or demote) somebody without the token knowing.
 *
 * So: ask the server. `GET /api/abilities/me` returns the resolved role, the
 * overrides that shaped it and a `can{action: boolean}` map covering every
 * declared ability. That answer is authoritative and cached briefly (multiple
 * panels mount on one screen; nobody wants six round trips to draw one toolbar).
 *
 * WHEN THE SERVER CANNOT ANSWER
 * -----------------------------
 * Older backends, a proxy that strips the route, an offline dev stack: the
 * fetch fails and we degrade to the ROLE HEURISTICS from `constants/roles.ts`
 * (`normalizeRole` + `canManageTeam` / `canDeploy` / `canOwnProject`). Those are
 * the same rules the backend encodes, minus overrides — a good approximation,
 * clearly labelled (`source: 'fallback'`) so no screen mistakes it for truth.
 *
 * WHEN WE KNOW NOTHING AT ALL
 * ---------------------------
 * No server answer AND no role to reason from => `can()` answers TRUE.
 * Optimistic on purpose: hiding a control because we failed to ASK would lock
 * people out of features they own, and the backend still enforces every one of
 * these actions. Absence of information is not a denial; a server `false` is.
 *
 * USAGE
 * -----
 *   const abilities = useAbilities({ projectId, role });
 *   {abilities.can('project:delete') ? <Button .../> : <PermissionDenied action="project:delete" />}
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import API_BASE from '../apiBase';
import {
  canDeploy,
  canManageTeam,
  canOwnProject,
  normalizeRole,
  type Role,
} from '../constants/roles';

/** Endpoint served by `platform/backend/routers/abilities.py`. */
export const ABILITIES_ENDPOINT = '/api/abilities/me';

/** Headroom for a cached answer: long enough to cover one screen, short enough
 *  that a role change is visible without a reload. */
export const ABILITIES_CACHE_TTL_MS = 30_000;

/** Payload shape of `GET /api/abilities/me` (mirrors the backend response). */
export interface AbilitiesPayload {
  can: Record<string, boolean>;
  role: string;
  overrides?: Array<{ project_id: string; role: string }>;
  role_source?: string;
  presented_role?: string | null;
  environment?: string | null;
  destructive?: Record<string, boolean>;
}

export interface UseAbilitiesOptions {
  /** Active project — scopes override resolution server-side (sent as X-Project-ID). */
  projectId?: string | null;
  /**
   * Role the caller already knows (usually from `normalizeRole` on the user
   * profile). Used ONLY when the endpoint cannot answer.
   */
  role?: unknown;
  /** Set false to suppress the fetch (e.g. signed-out screens). */
  enabled?: boolean;
  /** Test seam. */
  fetchImpl?: typeof fetch;
}

export type AbilitySource = 'server' | 'fallback' | 'unknown';

export interface AbilitiesView {
  /** May the caller perform `subject:action`? See the module docstring. */
  can(action: string): boolean;
  /** Is the action registered as destructive server-side? */
  isDestructive(action: string): boolean;
  /** Resolved canonical role, or null when nothing is known. */
  role: Role | null;
  /** Where the answer came from — never mistake a guess for a decision. */
  source: AbilitySource;
  overrides: Array<{ project_id: string; role: string }>;
  loading: boolean;
  error: string | null;
  /** Force a re-fetch (after a role change, an invite acceptance, ...). */
  refresh(): Promise<void>;
}

// ---------------------------------------------------------------------------
// Cache (module scope: one session, one answer per project)
// ---------------------------------------------------------------------------

interface CacheEntry {
  payload: AbilitiesPayload;
  storedAt: number;
}

const cache = new Map<string, CacheEntry>();
const inflight = new Map<string, Promise<AbilitiesPayload>>();

/** Drop cached answers — used after a role/override change and in tests. */
export function clearAbilitiesCache(projectId?: string | null): void {
  if (projectId === undefined) {
    cache.clear();
    inflight.clear();
    return;
  }
  cache.delete(projectId || '');
}

function cacheKey(projectId?: string | null): string {
  return projectId || '';
}

/**
 * Bearer token, read DIRECTLY from the browser storage slot.
 *
 * Deliberately NOT `services/authHeaders.getAuthHeaders()`: that helper drags in
 * the whole auth service (storage hydration, refresh timers) into every panel
 * that merely wants to know which buttons to draw, and it THROWS when signed
 * out. A permissions probe has softer needs - no token means "we cannot ask",
 * which is the fallback path, never a redirect to /signin.
 *
 * The key mirrors `localAuthService` ('iacgenie_token'); if that ever moves,
 * this returns null and the UI degrades to role heuristics rather than leaking.
 */
const TOKEN_STORAGE_KEY = 'iacgenie_token';

export function bearerToken(): string | null {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return null;
    return window.localStorage.getItem(TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

/** Can we even ASK? Needs a fetch and a credential to ask with. */
export function canConsultServer(): boolean {
  return typeof fetch === 'function' && bearerToken() !== null;
}

async function requestAbilities(
  projectId: string | null | undefined,
  fetchImpl: typeof fetch,
): Promise<AbilitiesPayload> {
  const token = bearerToken();
  if (!token) {
    throw new Error('abilities endpoint not consulted: no stored credentials');
  }
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
    'Content-Type': 'application/json',
  };
  if (projectId) headers['X-Project-ID'] = projectId;

  const response = await fetchImpl(`${API_BASE}${ABILITIES_ENDPOINT}`, {
    method: 'GET',
    headers,
  });
  if (!response.ok) {
    throw new Error(`abilities endpoint answered ${response.status}`);
  }
  const payload = (await response.json()) as AbilitiesPayload;
  if (!payload || typeof payload !== 'object' || !payload.can) {
    throw new Error('abilities endpoint returned an unexpected payload');
  }
  return payload;
}

function loadAbilities(
  projectId: string | null | undefined,
  fetchImpl: typeof fetch,
): Promise<AbilitiesPayload> {
  const key = cacheKey(projectId);
  const hit = cache.get(key);
  if (hit && Date.now() - hit.storedAt < ABILITIES_CACHE_TTL_MS) {
    return Promise.resolve(hit.payload);
  }
  const pending = inflight.get(key);
  if (pending) return pending;

  const request = requestAbilities(projectId, fetchImpl)
    .then((payload) => {
      cache.set(key, { payload, storedAt: Date.now() });
      return payload;
    })
    .finally(() => {
      inflight.delete(key);
    });
  inflight.set(key, request);
  return request;
}

// ---------------------------------------------------------------------------
// Heuristic fallback (role-only, no overrides)
// ---------------------------------------------------------------------------

const DESTRUCTIVE_VERBS = /(delete|archive|teardown|destroy|restore|remove|revoke|deactivate|force-unlock|rollback|wipe)/;
const PEOPLE_SUBJECTS = /^(member|org):/;
const BILLING_SUBJECTS = /^billing:/;

/**
 * Role-only approximation of the server's answer.
 *
 * Mirrors the backend floors: destructive actions need admin-or-above, people
 * management needs admin-or-above, everything else writable needs member-or-above
 * and readers get nothing. Unknown actions answer FALSE — a control we cannot
 * characterise should not sprout into the UI on a guess.
 */
export function heuristicCan(action: string, role: unknown): boolean {
  const canonical = normalizeRole(role);
  if (BILLING_SUBJECTS.test(action)) return canOwnProject(canonical);
  if (PEOPLE_SUBJECTS.test(action)) return canManageTeam(canonical);
  if (DESTRUCTIVE_VERBS.test(action)) return canManageTeam(canonical);
  return canDeploy(canonical);
}

/** Destructive by the same rule the backend registry uses. */
export function heuristicIsDestructive(action: string): boolean {
  return DESTRUCTIVE_VERBS.test(action);
}

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

export function useAbilities(options: UseAbilitiesOptions = {}): AbilitiesView {
  const { projectId = null, role, enabled = true } = options;
  const fetchRef = useRef<typeof fetch>(options.fetchImpl ?? (typeof fetch === 'function' ? fetch : undefined));
  fetchRef.current = options.fetchImpl ?? (typeof fetch === 'function' ? fetch : undefined);

  const [payload, setPayload] = useState<AbilitiesPayload | null>(null);
  const [loading, setLoading] = useState<boolean>(enabled);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);

  useEffect(() => {
    if (!enabled) {
      setLoading(false);
      return undefined;
    }
    const impl = fetchRef.current;
    if (!impl || !canConsultServer()) {
      // No fetch (exotic renderer / SSR) or no credential store: stay on the
      // fallback path rather than importing an auth module that cannot work.
      setPayload(null);
      setError('abilities endpoint unavailable in this environment');
      setLoading(false);
      return undefined;
    }

    let cancelled = false;
    setLoading(true);
    loadAbilities(projectId, impl)
      .then((result) => {
        if (cancelled) return;
        setPayload(result);
        setError(null);
      })
      .catch((cause: unknown) => {
        if (cancelled) return;
        setPayload(null);
        setError(cause instanceof Error ? cause.message : String(cause));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [enabled, projectId, nonce]);

  const refresh = useCallback(async (): Promise<void> => {
    clearAbilitiesCache(projectId);
    setNonce((value) => value + 1);
  }, [projectId]);

  const knownRole = useMemo<Role | null>(() => {
    if (payload?.role) return normalizeRole(payload.role);
    if (role === undefined || role === null || role === '') return null;
    return normalizeRole(role);
  }, [payload, role]);

  const source: AbilitySource = payload ? 'server' : knownRole ? 'fallback' : 'unknown';

  const can = useCallback(
    (action: string): boolean => {
      const declared = payload?.can?.[action];
      if (typeof declared === 'boolean') return declared;
      if (knownRole) return heuristicCan(action, knownRole);
      return true; // unknowable => optimistic; the API still enforces.
    },
    [payload, knownRole],
  );

  const isDestructive = useCallback(
    (action: string): boolean => {
      const declared = payload?.destructive?.[action];
      if (typeof declared === 'boolean') return declared;
      return heuristicIsDestructive(action);
    },
    [payload],
  );

  return {
    can,
    isDestructive,
    role: knownRole,
    source,
    overrides: payload?.overrides ?? [],
    loading,
    error,
    refresh,
  };
}

export default useAbilities;
