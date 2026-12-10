// SPDX-License-Identifier: MPL-2.0
/**
 * Unit tests for the pricing HTTP client (F3.5).
 *
 * The transport is swapped with `__setFetchImpl`, so these assert the wire contract:
 * path, verb, JSON body, and honest error propagation. The `estimate` cases also pin
 * the fail-closed reading of the response — an unknown price stays null and the
 * coverage counters survive untouched.
 */
import { afterEach, describe, expect, it } from 'vitest';
import {
  CostApiError,
  __setFetchImpl,
  budgetStatus,
  estimate,
  getAssumptions,
  pricesStatus,
  putAssumptions,
  toAmount,
} from '../services/costService';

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
    text: async () => JSON.stringify(body),
  }) as unknown as Response;

const installResponder = (handler: (call: RecordedCall) => Response) => {
  calls = [];
  __setFetchImpl(async (url, init) => {
    const call: RecordedCall = { url, init };
    calls.push(call);
    return handler(call);
  });
};

const lastBody = (): Record<string, unknown> =>
  JSON.parse(String(calls[calls.length - 1]?.init?.body ?? '{}')) as Record<string, unknown>;

afterEach(() => {
  __setFetchImpl(null);
});

describe('costService.estimate', () => {
  it('posts a plan document with the project and a defaulted region', async () => {
    installResponder(() =>
      respond(200, {
        breakdown: [
          {
            address: 'aws_s3_bucket.assets',
            resource_type: 'aws_s3_bucket',
            quote: { monthly_usd: '1.2500', price_status: 'known', confidence: 'medium' },
          },
          {
            address: 'aws_ecs_service.api',
            resource_type: 'aws_ecs_service',
            quote: { monthly_usd: null, price_status: 'unknown_price', confidence: 'low' },
          },
        ],
        total_monthly_usd: '1.2500',
        coverage: { priced: 1, unknown: 1 },
        prices_as_of: '2026-01-15',
        source: 'seed',
      })
    );

    const doc = await estimate({ projectId: 'proj-1', planJson: { format_version: '1.2', resource_changes: [] } });

    expect(calls[0].url).toContain('/api/cost/estimate');
    expect(calls[0].init?.method).toBe('POST');
    expect(lastBody()).toEqual({
      region: 'us-east-1',
      project_id: 'proj-1',
      plan_json: { format_version: '1.2', resource_changes: [] },
    });
    expect(doc.total_monthly_usd).toBe('1.2500');
    expect(doc.coverage).toEqual({ priced: 1, unknown: 1 });
    expect(doc.prices_as_of).toBe('2026-01-15');
    // Fail-closed: the unpriced row keeps a NULL money value.
    expect(doc.breakdown[1].quote?.monthly_usd).toBeNull();
  });

  it('honours an explicit region and sends specs when no plan is given', async () => {
    installResponder(() => respond(200, { breakdown: [], total_monthly_usd: '0', coverage: { priced: 0, unknown: 0 } }));

    await estimate({ region: 'eu-west-1', specs: [{ service: 'AmazonEC2', instance_type: 't3.medium' }] });

    expect(lastBody()).toEqual({
      region: 'eu-west-1',
      specs: [{ service: 'AmazonEC2', instance_type: 't3.medium' }],
    });
  });

  it('throws with the status when the estimator rejects the input', async () => {
    installResponder(() => respond(422, { detail: { message: 'Provide exactly one of plan_json or specs' } }));
    const error = (await estimate({}).catch((err: unknown) => err)) as CostApiError;
    expect(error).toBeInstanceOf(CostApiError);
    expect(error.status).toBe(422);
    expect(error.message).toContain('Provide exactly one of');
  });
});

describe('costService reads', () => {
  it('gets prices status', async () => {
    installResponder(() => respond(200, { snapshots: [], seed_active: true, db_connected: false, notes: ['seed only'] }));
    const status = await pricesStatus();
    expect(calls[0].url).toContain('/api/cost/prices-status');
    expect(calls[0].init?.method).toBe('GET');
    expect(status.seed_active).toBe(true);
    expect(status.notes).toEqual(['seed only']);
  });

  it('reads assumptions for a project via the query string', async () => {
    installResponder(() =>
      respond(200, { project_id: 'p 1', values: { s3_gb_months: 100 }, persisted: false, note: 'no adapter' })
    );
    const assumptions = await getAssumptions('p 1');
    expect(calls[0].url).toContain('/api/cost/assumptions?project_id=p%201');
    expect(assumptions.persisted).toBe(false);
    expect(assumptions.values.s3_gb_months).toBe(100);
  });

  it('writes assumptions as {project_id, assumptions}', async () => {
    installResponder(() => respond(200, { project_id: 'p1', values: { s3_gb_months: 250 }, persisted: true, written: 1 }));
    const result = await putAssumptions('p1', { s3_gb_months: 250 });
    expect(calls[0].url).toContain('/api/cost/assumptions');
    expect(calls[0].init?.method).toBe('PUT');
    expect(lastBody()).toEqual({ project_id: 'p1', assumptions: { s3_gb_months: 250 } });
    expect(result.persisted).toBe(true);
  });

  it('asks for the budget posture of a project', async () => {
    installResponder(() => respond(200, { project_id: 'p1', budget_usd: '500.00', spent_usd: '120.00' }));
    const budget = await budgetStatus('p1');
    expect(calls[0].url).toContain('/api/cost/budget-status?project_id=p1');
    expect(budget.spent_usd).toBe('120.00');
  });

  it('refuses project-scoped reads without a project id', async () => {
    installResponder(() => respond(200, {}));
    await expect(getAssumptions('')).rejects.toBeInstanceOf(CostApiError);
    await expect(putAssumptions('', {})).rejects.toBeInstanceOf(CostApiError);
    await expect(budgetStatus('')).rejects.toBeInstanceOf(CostApiError);
    expect(calls).toHaveLength(0);
  });

  it('turns a transport failure into a status-0 CostApiError', async () => {
    __setFetchImpl(async () => {
      throw new Error('socket hang up');
    });
    const error = (await pricesStatus().catch((err: unknown) => err)) as CostApiError;
    expect(error.status).toBe(0);
    expect(error.message).toContain('socket hang up');
  });
});

describe('toAmount', () => {
  it('parses wire money without inventing zeros', () => {
    expect(toAmount('7.5920')).toBeCloseTo(7.592);
    expect(toAmount(3)).toBe(3);
    expect(toAmount(null)).toBeNull();
    expect(toAmount('n/a')).toBeNull();
    expect(toAmount(false)).toBeNull();
  });
});
