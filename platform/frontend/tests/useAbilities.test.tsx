// SPDX-License-Identifier: MPL-2.0
/**
 * F8.4 — `useAbilities` contract.
 *
 * Three behaviours are load-bearing and each gets a suite of its own:
 *   1. the SERVER answer wins (it knows about overrides and memberships);
 *   2. when the endpoint cannot answer, the ROLE HEURISTICS take over and the
 *      view says `source: 'fallback'` so no screen mistakes a guess for truth;
 *   3. when NEITHER is available the hook stays OPTIMISTIC — hiding a control
 *      because we failed to ask would lock people out of features they own.
 *
 * The cache is asserted too: one screen mounting several panels must not spend
 * one round trip per panel.
 */
import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';

import {
  ABILITIES_ENDPOINT,
  clearAbilitiesCache,
  heuristicCan,
  heuristicIsDestructive,
  useAbilities,
  type AbilitiesPayload,
} from '../hooks/useAbilities';

// The hook reads the bearer token straight from the credential slot (see its
// docstring) - seeding it here is what makes "can we ask?" true.
const TOKEN = 'test-token';

const PAYLOAD: AbilitiesPayload = {
  can: {
    'project:create': true,
    'project:delete': false,
    'deployment:create': true,
    'deployment:teardown': false,
    'member:remove': false,
    'tofu:apply': true,
  },
  role: 'member',
  role_source: 'membership',
  overrides: [{ project_id: 'proj-1', role: 'member' }],
  destructive: { 'project:delete': true, 'deployment:teardown': true, 'tofu:apply': true },
};

function jsonResponse(body: unknown, ok = true, status = 200): Response {
  return {
    ok,
    status,
    json: async () => body,
  } as unknown as Response;
}

describe('useAbilities', () => {
  beforeEach(() => {
    clearAbilitiesCache();
    vi.restoreAllMocks();
    window.localStorage.setItem('iacgenie_token', TOKEN);
  });

  afterEach(() => {
    clearAbilitiesCache();
  });

  it('asks /api/abilities/me with the project hint and adopts the server answer', async () => {
    const fetchMock = vi.fn(async () => jsonResponse(PAYLOAD));

    const { result } = renderHook(() => useAbilities({ projectId: 'proj-1', fetchImpl: fetchMock as unknown as typeof fetch }));

    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain(ABILITIES_ENDPOINT);
    expect((init.headers as Record<string, string>)['X-Project-ID']).toBe('proj-1');
    expect((init.headers as Record<string, string>).Authorization).toBe(`Bearer ${TOKEN}`);

    expect(result.current.source).toBe('server');
    expect(result.current.role).toBe('member');
    expect(result.current.overrides).toEqual([{ project_id: 'proj-1', role: 'member' }]);
    expect(result.current.can('project:create')).toBe(true);
    expect(result.current.can('project:delete')).toBe(false);
    expect(result.current.isDestructive('project:delete')).toBe(true);
  });

  it('lets a server-promoted override beat the locally-known role', async () => {
    const promoted: AbilitiesPayload = {
      ...PAYLOAD,
      role: 'admin',
      role_source: 'override',
      can: { ...PAYLOAD.can, 'project:delete': true, 'member:remove': true },
    };
    const fetchMock = vi.fn(async () => jsonResponse(promoted));

    const { result } = renderHook(() =>
      useAbilities({ role: 'viewer', fetchImpl: fetchMock as unknown as typeof fetch }),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));

    // The token/profile said viewer; the server says admin-on-this-project.
    expect(result.current.role).toBe('admin');
    expect(result.current.can('project:delete')).toBe(true);
    expect(result.current.can('member:remove')).toBe(true);
  });

  it('falls back to role heuristics when the endpoint is unreachable', async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ detail: 'nope' }, false, 404));

    const viewer = renderHook(() =>
      useAbilities({ role: 'viewer', fetchImpl: fetchMock as unknown as typeof fetch }),
    );
    await waitFor(() => expect(viewer.result.current.loading).toBe(false));
    expect(viewer.result.current.source).toBe('fallback');
    expect(viewer.result.current.error).toBeTruthy();
    expect(viewer.result.current.can('project:delete')).toBe(false);
    expect(viewer.result.current.can('project:create')).toBe(false);

    const owner = renderHook(() =>
      useAbilities({ role: 'owner', fetchImpl: fetchMock as unknown as typeof fetch }),
    );
    await waitFor(() => expect(owner.result.current.loading).toBe(false));
    expect(owner.result.current.can('project:delete')).toBe(true);
    expect(owner.result.current.can('deployment:create')).toBe(true);
  });

  it('survives a throwing fetch without breaking the screen', async () => {
    const fetchMock = vi.fn(async () => {
      throw new Error('network down');
    });
    const { result } = renderHook(() =>
      useAbilities({ role: 'member', fetchImpl: fetchMock as unknown as typeof fetch }),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.source).toBe('fallback');
    expect(result.current.error).toMatch(/network down/);
    expect(result.current.can('project:create')).toBe(true);
  });

  it('stays optimistic when nothing is known at all', async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ detail: 'nope' }, false, 500));
    const { result } = renderHook(() => useAbilities({ fetchImpl: fetchMock as unknown as typeof fetch }));
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.source).toBe('unknown');
    expect(result.current.role).toBeNull();
    // Unknown is NOT denial: the API still enforces, the UI does not guess.
    expect(result.current.can('project:delete')).toBe(true);
  });

  it('caches one answer per project and re-fetches only after a refresh', async () => {
    const fetchMock = vi.fn(async () => jsonResponse(PAYLOAD));
    const impl = fetchMock as unknown as typeof fetch;

    const first = renderHook(() => useAbilities({ projectId: 'proj-1', fetchImpl: impl }));
    await waitFor(() => expect(first.result.current.loading).toBe(false));

    const second = renderHook(() => useAbilities({ projectId: 'proj-1', fetchImpl: impl }));
    await waitFor(() => expect(second.result.current.loading).toBe(false));
    expect(fetchMock).toHaveBeenCalledTimes(1); // shared cache

    const other = renderHook(() => useAbilities({ projectId: 'proj-2', fetchImpl: impl }));
    await waitFor(() => expect(other.result.current.loading).toBe(false));
    expect(fetchMock).toHaveBeenCalledTimes(2); // different tenant scope

    await act(async () => {
      await first.result.current.refresh();
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
  });

  it('takes the fallback path when there are no stored credentials', async () => {
    window.localStorage.removeItem('iacgenie_token');
    const fetchMock = vi.fn(async () => jsonResponse(PAYLOAD));
    const { result } = renderHook(() =>
      useAbilities({ role: 'viewer', fetchImpl: fetchMock as unknown as typeof fetch }),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));

    // Asking without credentials would only earn a 401 - do not bother.
    expect(fetchMock).not.toHaveBeenCalled();
    expect(result.current.source).toBe('fallback');
    expect(result.current.can('project:delete')).toBe(false);
  });

  it('skips the network entirely when disabled', async () => {
    const fetchMock = vi.fn(async () => jsonResponse(PAYLOAD));
    const { result } = renderHook(() =>
      useAbilities({ enabled: false, role: 'viewer', fetchImpl: fetchMock as unknown as typeof fetch }),
    );

    expect(fetchMock).not.toHaveBeenCalled();
    expect(result.current.loading).toBe(false);
    expect(result.current.source).toBe('fallback');
    expect(result.current.can('project:delete')).toBe(false);
  });
});

describe('heuristic fallback rules', () => {
  it('mirrors the backend floors: destructive/people need admin+, writes need member+', () => {
    expect(heuristicCan('project:delete', 'viewer')).toBe(false);
    expect(heuristicCan('project:delete', 'member')).toBe(false);
    expect(heuristicCan('project:delete', 'admin')).toBe(true);
    expect(heuristicCan('member:remove', 'admin')).toBe(true);
    expect(heuristicCan('deployment:create', 'member')).toBe(true);
    expect(heuristicCan('deployment:create', 'viewer')).toBe(false);
    // Legacy spellings arrive through normalizeRole before ever landing here.
    expect(heuristicCan('project:delete', 'Administrator')).toBe(true);
    expect(heuristicCan('project:delete', 'wizard')).toBe(false); // unknown => member
  });

  it('flags destructive verbs the same way the backend registry does', () => {
    expect(heuristicIsDestructive('deployment:teardown')).toBe(true);
    expect(heuristicIsDestructive('state:restore')).toBe(true);
    expect(heuristicIsDestructive('license:deactivate')).toBe(true);
    expect(heuristicIsDestructive('project:create')).toBe(false);
    expect(heuristicIsDestructive('drift:scan')).toBe(false);
  });
});
