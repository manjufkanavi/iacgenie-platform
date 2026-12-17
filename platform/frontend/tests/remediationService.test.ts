// SPDX-License-Identifier: MPL-2.0
/**
 * T4 (kanban t_85105564) — remediationService envelope tolerance + honesty.
 *
 * Mirrors tests/driftService.test.ts: `globalThis.fetch` is stubbed with a
 * recorder handing back canned Response-shaped doubles. What is asserted is the
 * part a reviewer cannot see from the UI — the URL, the request bodies, the
 * {item, decision|rollback} envelopes the shipped backend answers with, and the
 * fact that a non-2xx answer THROWS with the server's authored message instead
 * of resolving to a fabricated success.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  approveProposal,
  getProposalTimeline,
  listProposals,
  rejectProposal,
  retryApply,
  rollbackProposal,
} from '../services/remediationService';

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

const PROPOSAL = {
  id: 'prop-42',
  project_id: 'proj-7',
  drift_event_id: 'drift-99',
  status: 'drafted',
  title: 'Converge SG ingress to code',
  summary: '',
  diff_files: [],
  impacted_resources: [],
  gates: [],
  blast_radius: null,
  rollback_plan: null,
  change_windows: null,
  emergency_roles: [],
  created_by_agent: 'remediation-agent',
  created_at: '2026-03-01T12:00:00+00:00',
  approved_by: null,
  approved_at: null,
  window_ok: null,
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('remediationService.listProposals', () => {
  it('handles both bare array and {items} response envelopes', async () => {
    installResponder(() => respond(200, { items: [PROPOSAL] }));
    const wrapped = await listProposals();
    expect(wrapped).toHaveLength(1);
    expect(wrapped[0].id).toBe('prop-42');

    installResponder(() => respond(200, [PROPOSAL]));
    const bare = await listProposals('drafted');
    expect(bare).toHaveLength(1);
    // The filter travels as a query param — the backend implements ?status=.
    const query = new URL(calls[calls.length - 1].url, 'http://x').searchParams;
    expect(query.get('status')).toBe('drafted');
  });
});

describe('remediationService decisions', () => {
  it('returns the {item, apply_queued, decision} envelope from the backend', async () => {
    installResponder(() =>
      respond(200, {
        item: { ...PROPOSAL, status: 'approved', approved_by: 'uid-1' },
        apply_queued: true,
        decision: { approved_by: 'uid-1', window_ok: true },
      }),
    );

    const envelope = await approveProposal('prop-42', 'looks right');

    expect(envelope.item.status).toBe('approved');
    expect(envelope.apply_queued).toBe(true);
    expect(envelope.decision).toEqual({ approved_by: 'uid-1', window_ok: true });
    expect(new URL(calls[0].url, 'http://x').pathname).toBe(
      '/api/remediation/proposals/prop-42/approve',
    );
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ comment: 'looks right' });
  });

  it('returns the {item, decision} envelope on reject', async () => {
    installResponder(() =>
      respond(200, {
        item: { ...PROPOSAL, status: 'rejected' },
        decision: { rejected_by: 'uid-1', reason: 'wrong fix' },
      }),
    );

    const envelope = await rejectProposal('prop-42', 'wrong fix');

    expect(envelope.item.status).toBe('rejected');
    expect(envelope.decision.reason).toBe('wrong fix');
    expect(new URL(calls[0].url, 'http://x').pathname).toBe(
      '/api/remediation/proposals/prop-42/reject',
    );
  });
});

describe('remediationService.rollbackProposal', () => {
  it('posts to /api/remediation/proposals/{id}/rollback and returns {item, rollback}', async () => {
    installResponder(() =>
      respond(200, {
        item: { ...PROPOSAL, status: 'rolled_back' },
        rollback: { restored: true, verified_sha256: 'abc123' },
      }),
    );

    const envelope = await rollbackProposal('prop-42');

    expect(new URL(calls[0].url, 'http://x').pathname).toBe(
      '/api/remediation/proposals/prop-42/rollback',
    );
    expect(calls[0].init?.method).toBe('POST');
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({});
    expect(envelope.item.status).toBe('rolled_back');
    expect(envelope.rollback.restored).toBe(true);
  });
});

describe('remediationService error honesty', () => {
  it('throws with the server-authored message on a non-OK response', async () => {
    installResponder(() =>
      respond(409, {
        detail: {
          error: 'INVALID_TRANSITION',
          message: "A proposal in status 'applied' cannot be decided.",
        },
      }),
    );

    await expect(approveProposal('prop-42')).rejects.toThrow(
      "A proposal in status 'applied' cannot be decided.",
    );
  });
});

describe('remediationService.listProposals project scoping (kanban T5)', () => {
  it('sends ?project=p1 when only a project is given', async () => {
    installResponder(() => respond(200, { items: [PROPOSAL] }));

    const rows = await listProposals(undefined, 'p1');

    expect(rows).toHaveLength(1);
    const query = new URL(calls[calls.length - 1].url, 'http://x').searchParams;
    expect(query.get('project')).toBe('p1');
    expect(query.get('status')).toBeNull();
  });

  it('combines status and project filters', async () => {
    installResponder(() => respond(200, { items: [PROPOSAL] }));

    await listProposals('approved', 'p1');

    const query = new URL(calls[calls.length - 1].url, 'http://x').searchParams;
    expect(query.get('status')).toBe('approved');
    expect(query.get('project')).toBe('p1');
  });

  it('sends no query when neither filter is given (regression guard)', async () => {
    installResponder(() => respond(200, { items: [PROPOSAL] }));

    await listProposals();

    expect(new URL(calls[0].url, 'http://x').search).toBe('');
  });
});

describe('remediationService.retryApply (kanban T2 contract)', () => {
  it('posts {} to /proposals/{id}/apply-retry and returns {item, apply_queued}', async () => {
    installResponder(() =>
      respond(200, { item: { ...PROPOSAL, status: 'approved' }, apply_queued: true }),
    );

    const envelope = await retryApply('prop-42');

    expect(new URL(calls[0].url, 'http://x').pathname).toBe(
      '/api/remediation/proposals/prop-42/apply-retry',
    );
    expect(calls[0].init?.method).toBe('POST');
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({});
    expect(envelope.apply_queued).toBe(true);
    expect(envelope.item.status).toBe('approved');
  });

  it('discloses a broker fault as apply_queued:false on a 200 (fail-closed, disclosed)', async () => {
    installResponder(() =>
      respond(200, { item: { ...PROPOSAL, status: 'approved' }, apply_queued: false }),
    );

    const envelope = await retryApply('prop-42');

    // 200 is NOT an error — the disclosure IS the answer.
    expect(envelope.apply_queued).toBe(false);
  });

  it('throws with the server message when the status refuses re-queue', async () => {
    installResponder(() =>
      respond(409, {
        detail: {
          error: 'INVALID_STATUS',
          message:
            "A proposal in status 'drafted' cannot be re-queued for apply; only approved proposals can.",
        },
      }),
    );

    await expect(retryApply('prop-42')).rejects.toThrow(/only approved proposals can/);
  });
});

describe('remediationService.getProposalTimeline', () => {
  it('GETs the timeline URL and tolerates both envelope shapes', async () => {
    installResponder(() =>
      respond(200, {
        items: [
          {
            id: 'a1',
            action: 'remediation.proposal.approved',
            actor_user_id: 'uid-1',
            created_at: '2026-03-01T13:00:00+00:00',
            details: { comment: 'lgtm' },
          },
        ],
      }),
    );
    const items = await getProposalTimeline('prop-42');
    expect(items).toHaveLength(1);
    expect(items[0].action).toBe('remediation.proposal.approved');
    const url = new URL(calls[calls.length - 1].url, 'http://x');
    expect(url.pathname).toBe('/api/remediation/proposals/prop-42/timeline');

    installResponder(() => respond(200, []));
    expect(await getProposalTimeline('prop-42')).toEqual([]);
  });

  it('throws with the server message on a non-2xx answer', async () => {
    installResponder(() =>
      respond(404, { detail: { message: "No remediation proposal with id 'nope'." } }),
    );
    await expect(getProposalTimeline('nope')).rejects.toThrow(
      "No remediation proposal with id 'nope'.",
    );
  });
});
