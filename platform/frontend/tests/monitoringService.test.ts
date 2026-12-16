// SPDX-License-Identifier: MPL-2.0
/**
 * kanban t_9c9d8175 — monitoringService wire contract + error idiom.
 *
 * Nothing here touches a socket: `globalThis.fetch` is stubbed with a recorder
 * that hands back canned `Response`-shaped doubles (same pattern as
 * `tests/driftService.test.ts`). What is asserted is what a reviewer cannot see
 * from the UI: the URL shape, the partial-update body, and the fact that a 403
 * arrives as an {@link ApiRequestError} carrying the SERVER's authored message
 * and machine-readable code so the panel can degrade gracefully.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { monitoringService } from '../services/monitoringService';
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

const STORED = {
  project_id: 'proj-1',
  configured: true,
  cadence_hours: 24,
  jitter_minutes: 30,
  layers_enabled: { layer_a: true, layer_b: false, cm: false },
  cm_adapters: { ansible: true, chef: false, puppet: false },
  enabled: true,
  updated_at: '2026-03-01T12:00:00+00:00',
};

beforeEach(() => {
  localStorage.setItem('iacgenie_token', 'tok-test');
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('monitoringService.getSchedule', () => {
  it('GETs /api/monitoring/schedules?project=<encoded id> and returns the stored view', async () => {
    installResponder(() => respond(200, STORED));

    const schedule = await monitoringService.getSchedule('proj-1');

    const url = new URL(calls[0].url, 'http://x');
    expect(url.pathname).toBe('/api/monitoring/schedules');
    expect(url.searchParams.get('project')).toBe('proj-1');
    expect(schedule.configured).toBe(true);
    expect(schedule.cadence_hours).toBe(24);
  });

  it('URL-encodes project ids with reserved characters', async () => {
    installResponder(() => respond(200, STORED));

    await monitoringService.getSchedule('proj 1/deep');

    expect(calls[0].url).toContain('project=proj%201%2Fdeep');
  });

  it('passes configured:false through untouched (defaults are not a lie to rewrite)', async () => {
    installResponder(() => respond(200, { ...STORED, configured: false, cadence_hours: 24 }));

    const schedule = await monitoringService.getSchedule('proj-1');

    expect(schedule.configured).toBe(false);
  });
});

describe('monitoringService.saveSchedule', () => {
  it('PUTs the JSON body verbatim to the same project-scoped URL', async () => {
    installResponder(() => respond(200, { ...STORED, cadence_hours: 12 }));

    const update = {
      cadence_hours: 12,
      jitter_minutes: 15,
      layers_enabled: { layer_a: true, layer_b: true, cm: false },
      enabled: true,
    };
    const stored = await monitoringService.saveSchedule('proj-1', update);

    const url = new URL(calls[0].url, 'http://x');
    expect(calls[0].init?.method).toBe('PUT');
    expect(url.searchParams.get('project')).toBe('proj-1');
    // Verbatim — the service must not add keys the caller omitted (cm_adapters!)
    // or clamp bounds the server owns.
    expect(JSON.parse(String(calls[0].init?.body))).toEqual(update);
    expect(stored.cadence_hours).toBe(12);
  });
});

describe('monitoringService error idiom (readApiError)', () => {
  it('throws ApiRequestError with status/code/message from the 403 envelope', async () => {
    installResponder(() =>
      respond(403, {
        detail: {
          error: 'forbidden',
          message: 'Only project owners and admins can change monitoring schedules.',
          code: 'MONITORING_MANAGER_REQUIRED',
        },
      }),
    );

    const error = await monitoringService
      .saveSchedule('proj-1', { enabled: false })
      .catch((err: unknown) => err);

    expect(error).toBeInstanceOf(ApiRequestError);
    const apiError = error as ApiRequestError;
    expect(apiError.status).toBe(403);
    expect(apiError.code).toBe('MONITORING_MANAGER_REQUIRED');
    expect(apiError.message).toBe('Only project owners and admins can change monitoring schedules.');
  });

  it('surfaces the 422 UNKNOWN_LAYER sentence verbatim', async () => {
    installResponder(() =>
      respond(422, {
        detail: { error: 'validation', message: 'Unknown layer: layer_z', code: 'UNKNOWN_LAYER' },
      }),
    );

    const error = await monitoringService
      .saveSchedule('proj-1', { layers_enabled: {} })
      .catch((err: unknown) => err);

    expect((error as ApiRequestError).message).toBe('Unknown layer: layer_z');
    expect((error as ApiRequestError).code).toBe('UNKNOWN_LAYER');
  });

  it('surfaces the 503 DATABASE_UNAVAILABLE sentence verbatim', async () => {
    installResponder(() =>
      respond(503, {
        detail: { error: 'unavailable', message: 'Monitoring storage is unavailable', code: 'DATABASE_UNAVAILABLE' },
      }),
    );

    const error = await monitoringService.getSchedule('proj-1').catch((err: unknown) => err);

    expect((error as ApiRequestError).status).toBe(503);
    expect((error as ApiRequestError).message).toBe('Monitoring storage is unavailable');
  });
});
