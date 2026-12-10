// SPDX-License-Identifier: MPL-2.0
/**
 * F9.4 — licenseService wire contract + §U0.4 honesty.
 *
 * No sockets here: `globalThis.fetch` is stubbed with a recorder returning
 * canned `Response`-shaped doubles. Asserted are the things a reviewer cannot
 * see from the page — the verb/path of each call, that the WHOLE grant file is
 * posted verbatim as `license_text`, that the instance id survives untouched
 * (a reformatted copy would yield a grant this install rejects), and that a
 * rejection THROWS with the server's authored sentence instead of resolving to
 * something that reads like success.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { licenseService } from '../services/licenseService';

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

const STATUS_PAYLOAD = {
  state: 'expiring_soon',
  licensed: true,
  instance_id: 'Inst-A1B2/+/opaque==',
  edition: 'enterprise',
  customer: 'Acme Corp',
  product: 'iacgenie',
  features: ['ai'],
  issued_at: '2026-01-01T00:00:00+00:00',
  expires_at: '2026-04-01T00:00:00+00:00',
  grace_ends_at: '2026-04-15T00:00:00+00:00',
  days_until_expiry: 12,
  days_in_grace_left: null,
  warning: 'Your license expires in 12 days.',
  error: null,
  enforcement_mode: 'warn-only',
  activations_supported: true,
};

beforeEach(() => {
  localStorage.setItem('iacgenie_token', 'tok-test');
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.removeItem('iacgenie_token');
});

describe('licenseService', () => {
  it('reads status from GET /api/license/status and relays it verbatim', async () => {
    installResponder(() => respond(200, STATUS_PAYLOAD));

    const status = await licenseService.getStatus();

    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe('/api/license/status');
    expect(calls[0].init?.method ?? 'GET').toBe('GET');
    // Countdown, warning sentence and enforcement posture are the SERVER'S —
    // the client must not recompute or soften any of them.
    expect(status.days_until_expiry).toBe(12);
    expect(status.warning).toBe('Your license expires in 12 days.');
    expect(status.enforcement_mode).toBe('warn-only');
  });

  it('requests the binding data a vendor signs against', async () => {
    installResponder(() =>
      respond(200, {
        instance_id: 'Inst-A1B2/+/opaque==',
        algorithm: 'Ed25519',
        issuer_key_fingerprint: 'aa:bb',
        accepts_wildcard_instance: true,
      }),
    );

    const binding = await licenseService.getBindingRequest();

    expect(calls[0].url).toBe('/api/license/binding-request');
    // Byte-for-byte: normalising this value would mint an unusable grant.
    expect(binding.instance_id).toBe('Inst-A1B2/+/opaque==');
  });

  it('posts the ENTIRE grant file as license_text', async () => {
    const grant = '{"payload": {...}}\n{"signature": "deadbeef"}\n';
    installResponder(() => respond(200, { message: 'License activated', state: STATUS_PAYLOAD }));

    const result = await licenseService.activate(grant);

    expect(calls[0].url).toBe('/api/license/activate');
    expect(calls[0].init?.method).toBe('POST');
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ license_text: grant });
    expect(result.state.state).toBe('expiring_soon');
  });

  it('removes the stored grant with DELETE /api/license', async () => {
    installResponder(() => respond(200, { removed: true, state: { ...STATUS_PAYLOAD, licensed: false } }));

    const result = await licenseService.deactivate();

    expect(calls[0].url).toBe('/api/license');
    expect(calls[0].init?.method).toBe('DELETE');
    expect(result.removed).toBe(true);
    expect(result.state.licensed).toBe(false);
  });

  it.each([
    [400, { detail: { error: 'INSTANCE_MISMATCH', message: 'Grant is bound to another instance.' } }, 'bound to another instance'],
    [400, { detail: { error: 'BAD_SIGNATURE', message: 'Signature does not verify.' } }, 'does not verify'],
    [503, { detail: { error: 'NO_PUBLIC_KEY', message: 'No issuer public key configured.' } }, 'No issuer public key configured.'],
  ])('surfaces a %i rejection with the backend\'s own message', async (status, body, fragment) => {
    installResponder(() => respond(status, body));

    await expect(licenseService.activate('garbage')).rejects.toThrow(fragment);
  });

  it('falls back to a plain detail string when the server sends one', async () => {
    installResponder(() => respond(403, { detail: 'Admin privileges required' }));

    await expect(licenseService.getBindingRequest()).rejects.toThrow('Admin privileges required');
  });
});
