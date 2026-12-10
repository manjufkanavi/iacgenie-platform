// SPDX-License-Identifier: MPL-2.0
/**
 * F8.7 — wire contract of `services/idpMappingService.ts`.
 *
 * The panel suite mocks this client, so nothing else would notice a wrong verb,
 * a mistyped path or a body the FastAPI models refuse. Pattern lifted from
 * `tests/orgServices.wire.test.ts`: record every fetch, assert URL + method +
 * JSON, and confirm a refusal surfaces the SERVER's sentence and reference code
 * rather than `response.statusText`.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { idpMappingService } from '../services/idpMappingService';

const LISTING_ITEM = {
  id: 'map-1',
  group: 'platform-leads',
  role: 'admin',
  enabled: true,
  note: null,
  created_at: null,
  updated_at: null,
};

const LISTING = {
  items: [LISTING_ITEM],
  total: 1,
  limit: 200,
  offset: 0,
  consulted_claims: ['realm_groups', 'groups'],
  mapping_enabled: true,
  assignable_roles: ['owner', 'admin', 'member', 'viewer'],
};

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
    clone() {
      return this;
    },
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

beforeEach(() => {
  localStorage.setItem('iacgenie_token', 'test-token');
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('idpMappingService wire contract', () => {
  it('lists mappings from the documented endpoint', async () => {
    installResponder(() => respond(200, LISTING));
    const listing = await idpMappingService.list();
    expect(calls[0]?.url).toMatch(/^\/api\/idp-mappings\?/);
    expect(calls[0]?.init?.method ?? 'GET').toBe('GET');
    expect(listing.consulted_claims).toEqual(['realm_groups', 'groups']);
  });

  it('posts the group/role/note triple and defaults `enabled` to true', async () => {
    installResponder(() => respond(200, LISTING_ITEM));
    await idpMappingService.upsert({ group: 'platform-leads', role: 'admin' });
    expect(calls[0]?.init?.method).toBe('POST');
    expect(calls[0]?.url).toBe('/api/idp-mappings');
    expect(JSON.parse(String(calls[0]?.init?.body))).toEqual({
      group: 'platform-leads',
      role: 'admin',
      enabled: true,
      note: null,
    });
  });

  it('patches and deletes by row id', async () => {
    installResponder(() => respond(200, LISTING_ITEM));
    await idpMappingService.update('map-1', { enabled: false });
    await idpMappingService.remove('map-1');
    expect(calls[0]?.init?.method).toBe('PUT');
    expect(calls[0]?.url).toContain('/api/idp-mappings/map-1');
    expect(JSON.parse(String(calls[0]?.init?.body))).toEqual({ enabled: false });
    expect(calls[1]?.init?.method).toBe('DELETE');
  });

  it('reads the caller’s own preview', async () => {
    installResponder(() =>
      respond(200, {
        groups: ['platform-leads'],
        consulted_claims: ['realm_groups', 'groups'],
        mapping_enabled: true,
        suggested_role: 'admin',
        matched_group: 'platform-leads',
        matched_groups: ['platform-leads'],
      }),
    );
    const preview = await idpMappingService.previewMine();
    expect(calls[0]?.url).toBe('/api/idp-mappings/preview');
    expect(preview.suggested_role).toBe('admin');
  });

  it('surfaces the server’s coded refusal instead of statusText', async () => {
    installResponder(() =>
      respond(422, {
        detail: {
          error: 'VALIDATION_ERROR',
          message: "role must be one of ['owner', 'admin', 'member', 'viewer']",
          code: 'INVALID_IDP_ROLE',
        },
      }),
    );
    await expect(idpMappingService.upsert({ group: 'x', role: 'superuser' })).rejects.toThrow(
      /role must be one of/,
    );
  });
});
