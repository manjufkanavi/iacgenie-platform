// SPDX-License-Identifier: MPL-2.0
/**
 * F2.8 — driftService param serialization + honesty.
 *
 * Nothing here touches a socket: `globalThis.fetch` is stubbed with a recorder that
 * hands back canned `Response`-shaped doubles. What is asserted is the part a
 * reviewer cannot see from the UI — the URL, the query encoding, and the fact that a
 * non-2xx answer THROWS with the server's authored message instead of resolving to
 * an empty list that would read as "nothing drifted".
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { driftService } from '../services/driftService';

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

const lastQuery = (): URLSearchParams => new URL(calls[calls.length - 1].url, 'http://x').searchParams;

const EVENT = {
  id: 'evt-1',
  workspace_id: 'ws-alpha',
  project_id: 'proj-alpha',
  source: 'tofu',
  scan_id: 'scan-1',
  resource_address: 'aws_instance.web',
  action: 'update',
  attribute_diff: [{ attribute: 'instance_type', before: 't3.small', after: 't3.medium' }],
  severity: 'high',
  status: 'open',
  effective_status: 'open',
  detected_at: '2026-03-01T12:00:00+00:00',
  created_at: '2026-03-01T12:00:00+00:00',
  updated_at: '2026-03-01T12:00:00+00:00',
  advisory_only: false,
};

beforeEach(() => {
  localStorage.setItem('iacgenie_token', 'tok-test');
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('driftService.listEvents', () => {
  it('joins array filters into comma lists and keeps scalars verbatim', async () => {
    installResponder(() => respond(200, { items: [EVENT], total: 1 }));

    await driftService.listEvents({
      workspace_id: 'ws alpha',
      source: 'tofu',
      severity: ['high', 'critical'],
      status: ['open', 'snoozed'],
      resource_address: 'aws_instance',
      limit: 25,
      offset: 50,
    });

    const query = lastQuery();
    expect(query.get('workspace_id')).toBe('ws alpha');
    expect(query.get('source')).toBe('tofu');
    expect(query.get('severity')).toBe('high,critical');
    expect(query.get('status')).toBe('open,snoozed');
    expect(query.get('resource_address')).toBe('aws_instance');
    expect(query.get('limit')).toBe('25');
    expect(query.get('offset')).toBe('50');
  });

  it('leaves CLAMPING to the server (bounds are theirs, not ours)', async () => {
    installResponder(() => respond(200, { items: [], total: 0 }));

    await driftService.listEvents({ limit: 5000, offset: -3 });

    const query = lastQuery();
    expect(query.get('limit')).toBe('5000');
    expect(query.get('offset')).toBe('-3');
  });

  it('omits empty filters instead of sending blank predicates', async () => {
    installResponder(() => respond(200, { items: [], total: 0 }));

    await driftService.listEvents({ workspace_id: '   ', severity: [], status: [] });

    const query = lastQuery();
    expect(query.get('workspace_id')).toBeNull();
    expect(query.get('severity')).toBeNull();
    expect(query.get('status')).toBeNull();
  });

  it('passes { items, total } through untouched', async () => {
    installResponder(() => respond(200, { items: [EVENT], total: 137 }));

    const page = await driftService.listEvents({});

    expect(page.total).toBe(137);
    expect(page.items).toHaveLength(1);
    // effective_status is the badge the UI must render — never recomputed here.
    expect(page.items[0].effective_status).toBe('open');
    expect(page.items[0].attribute_diff?.[0].attribute).toBe('instance_type');
  });

  it('throws with the server-authored message on a non-OK answer', async () => {
    installResponder(() =>
      respond(500, { detail: { error: 'DRIFT_QUERY_FAILED', message: 'Could not read drift events.' } }),
    );

    await expect(driftService.listEvents({})).rejects.toThrow('Could not read drift events.');
  });

  it('falls back to a plain sentence when the body is unusable', async () => {
    installResponder(() => ({
      ok: false,
      status: 502,
      statusText: 'Bad Gateway',
      json: async () => {
        throw new Error('not json');
      },
    }) as unknown as Response);

    await expect(driftService.listEvents({})).rejects.toThrow(/Failed to load drift events/);
  });
});

describe('driftService triage verbs', () => {
  it('acks, snoozes and resolves through the documented paths', async () => {
    installResponder(() => respond(200, { ...EVENT, effective_status: 'acknowledged' }));

    await driftService.ackEvent('evt-1');
    await driftService.snoozeEvent('evt-1', 24);
    await driftService.resolveEvent('evt-1', 'handled by hand');

    expect(calls.map((call) => new URL(call.url).pathname)).toEqual([
      '/api/drift/events/evt-1/ack',
      '/api/drift/events/evt-1/snooze',
      '/api/drift/events/evt-1/resolve',
    ]);
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({ hours: 24 });
    expect(JSON.parse(String(calls[2].init?.body))).toEqual({ note: 'handled by hand' });
  });

  it('surfaces a 409 refusal rather than swallowing it', async () => {
    installResponder(() =>
      respond(409, {
        detail: {
          error: 'DRIFT_EVENT_ALREADY_RESOLVED',
          message: "Drift event 'evt-1' is already 'resolved'.",
        },
      }),
    );

    await expect(driftService.ackEvent('evt-1')).rejects.toThrow(/already 'resolved'/);
  });

  it('queues a scan and reports where it landed', async () => {
    installResponder(() => respond(202, { enqueued: 1, queue: 'drift' }));

    const result = await driftService.triggerScan({ workspace_id: 'ws-alpha' });

    expect(result).toEqual({ enqueued: 1, queue: 'drift' });
    expect(calls[0].init?.method).toBe('POST');
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ workspace_id: 'ws-alpha' });
  });

  it('reads one event and its diff', async () => {
    installResponder((_call) =>
      _call.url.endsWith('/diff')
        ? respond(200, {
            event_id: 'evt-1',
            resource_address: null,
            action: null,
            severity: 'medium',
            attribute_diff: null,
            parsed: false,
          })
        : respond(200, EVENT),
    );

    const event = await driftService.getEvent('evt-1');
    const diff = await driftService.getEventDiff('evt-1');

    expect(event.id).toBe('evt-1');
    // parsed:false is the AGGREGATE signal — passed through, never invented.
    expect(diff.parsed).toBe(false);
    expect(calls[1].url).toContain('/api/drift/events/evt-1/diff');
  });
});

describe('driftService.listScans (B-3)', () => {
  it('encodes filters, comma-joins status, and sends limit/offset verbatim', async () => {
    installResponder(() => respond(200, { items: [], total: 0 }));

    await driftService.listScans({
      workspace_id: 'ws-alpha',
      project_id: 'proj-alpha',
      status: ['completed', 'failed'],
      limit: 200,
      offset: 50,
    });

    const query = lastQuery();
    expect(calls[0].url).toContain('/api/drift/scans');
    expect(query.get('workspace_id')).toBe('ws-alpha');
    expect(query.get('project_id')).toBe('proj-alpha');
    expect(query.get('status')).toBe('completed,failed');
    // Clamping is the server's job — the client must not rewrite these.
    expect(query.get('limit')).toBe('200');
    expect(query.get('offset')).toBe('50');
  });

  it('passes nulls through (a running scan has no finished_at)', async () => {
    const running = {
      id: 'scan-run-1',
      workspace_id: 'ws-alpha',
      project_id: null,
      layer: 'layer_a',
      tool: 'opentofu',
      status: 'running',
      classification: null,
      exit_code: null,
      started_at: '2026-03-02T08:00:00+00:00',
      finished_at: null,
    };
    installResponder(() => respond(200, { items: [running], total: 1 }));

    const page = await driftService.listScans({});

    expect(page.total).toBe(1);
    expect(page.items[0].finished_at).toBeNull();
    expect(page.items[0].classification).toBeNull();
  });

  it('throws with the server message when the query fails', async () => {
    installResponder(() =>
      respond(500, {
        detail: { error: 'query', message: 'SCAN_HISTORY_QUERY_FAILED', code: 'SCAN_HISTORY_QUERY_FAILED' },
      }),
    );

    await expect(driftService.listScans({})).rejects.toThrowError(/SCAN_HISTORY_QUERY_FAILED/);
  });
});

describe('driftService.listShadowHistory', () => {
  it('hits the history URL and passes the snapshots envelope UNTOUCHED', async () => {
    const snapshots = [
      {
        id: 'snap-1',
        workspace_id: 'ws-alpha',
        project_id: null,
        scan_started_at: '2026-03-02T09:00:00+00:00',
        scan_finished_at: null,
        total_resources: null,
        matched_resources: null,
        shadow_resources: null,
        status: 'running',
        error_detail: null,
        created_at: '2026-03-02T09:00:00+00:00',
        updated_at: '2026-03-02T09:00:00+00:00',
      },
    ];
    installResponder(() => respond(200, { snapshots, total: 1 }));

    const page = await driftService.listShadowHistory({ workspace_id: 'ws-alpha', limit: 50 });

    expect(calls[0].url).toContain('/api/drift/shadow-infra/history');
    expect(lastQuery().get('workspace_id')).toBe('ws-alpha');
    expect(lastQuery().get('limit')).toBe('50');
    // THE trap this mission must not fall into: the key is `snapshots`, not `items`.
    expect(page.snapshots).toEqual(snapshots);
    expect((page as unknown as { items?: unknown }).items).toBeUndefined();
  });
});

describe('driftService.triggerShadowScan', () => {
  it('POSTs the request and returns the minted 202 result', async () => {
    installResponder(() => respond(200, { queued: true, snapshot_id: 'snap-minted', queue: 'shadow' }));

    const result = await driftService.triggerShadowScan({ workspace_id: 'ws-alpha' });

    expect(result).toEqual({ queued: true, snapshot_id: 'snap-minted', queue: 'shadow' });
    expect(calls[0].url).toContain('/api/drift/shadow-infra/scan');
    expect(calls[0].init?.method).toBe('POST');
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ workspace_id: 'ws-alpha' });
  });

  it('throws with the server message on refusal (e.g. ability 403)', async () => {
    installResponder(() =>
      respond(403, { detail: { error: 'forbidden', message: 'ability drift:scan required', code: 'ABILITY_REQUIRED' } }),
    );

    await expect(driftService.triggerShadowScan({ workspace_id: 'ws-alpha' })).rejects.toThrowError(
      /ability drift:scan required/,
    );
  });
});
