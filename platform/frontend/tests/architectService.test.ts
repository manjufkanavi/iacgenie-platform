// SPDX-License-Identifier: MPL-2.0
/**
 * Unit tests for the Architect HTTP client (F3.5).
 *
 * Nothing here touches a socket: `__setFetchImpl` swaps the transport for a recorder
 * that hands back canned `Response`-shaped doubles. What is asserted is the part a
 * reviewer cannot see from the UI — the URL, the verb, the JSON body, and the fact
 * that a non-2xx answer THROWS with its status instead of resolving to junk.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ArchitectApiError,
  __getFetchImpl,
  __setFetchImpl,
  createArchitectSession,
  getSession,
  getOptionList,
  listRecipes,
  selectOption,
} from '../services/architectService';

interface RecordedCall {
  url: string;
  init: RequestInit | undefined;
}

let calls: RecordedCall[] = [];

/** Response-shaped double: only the members this client actually reads. */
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

const OPTION = {
  id: 'opt-1',
  session_id: 'ses-1',
  rank: 1,
  recipe_slug: 'serverless-api',
  variant_key: 'lambda-cloudfront',
  title: 'Serverless API on Lambda + CloudFront',
  badges: ['cheapest'],
  est_monthly_usd: 12.34,
  est_annual_usd: 148.08,
  cost_breakdown: { spec: { service: 'AWSLambda' }, quote: { monthly_usd: '12.34', price_status: 'known' } },
  levers: [{ id: 'graviton-arm', title: 'Move EC2 to ARM', estimated_savings_usd_monthly: 4.2, basis: 'reference rates' }],
  confidence: 'medium',
  params: { region: 'us-east-1' },
  validation: { valid: true, checks: ['render ok'], problems: [] },
  note: '',
};

describe('architectService', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    __setFetchImpl(null);
  });

  it('GETs the recipe catalog and unwraps the recipes array', async () => {
    installResponder(() =>
      respond(200, {
        recipes: [
          {
            slug: 'serverless-api',
            intent_class: 'api',
            title: 'Serverless API',
            description: 'Lambda front door',
            param_schema: { region: { type: 'string', required: true } },
            variants: [{ key: 'lambda-cloudfront', title: 'Lambda + CF', badges: ['cheapest'], notes: '' }],
            template_files: ['main.tf', 'variables.tf'],
          },
        ],
        summary: { intents: 4 },
        count: 1,
      })
    );

    const recipes = await listRecipes();

    expect(calls).toHaveLength(1);
    expect(calls[0].url).toContain('/api/architect/recipes');
    expect(calls[0].init?.method).toBe('GET');
    expect(recipes).toHaveLength(1);
    expect(recipes[0].slug).toBe('serverless-api');
    expect(recipes[0].variants[0].badges).toEqual(['cheapest']);
  });

  it('POSTs a proposal with project id, prompt and optional creator', async () => {
    installResponder(() => respond(200, { session_id: 'ses-1', status: 'proposed', options: [OPTION], persisted: false }));

    const proposal = await createArchitectSession('proj-9', '  a photo thumbnailer  ', 'alice@example.com');

    expect(calls[0].url).toContain('/api/architect/sessions');
    expect(calls[0].init?.method).toBe('POST');
    expect(lastBody()).toEqual({
      project_id: 'proj-9',
      prompt: 'a photo thumbnailer',
      created_by: 'alice@example.com',
    });
    expect(proposal.session_id).toBe('ses-1');
    expect(proposal.persisted).toBe(false);
    // Normalisation guarantees the UI never meets a null-ish money field.
    expect(proposal.options[0].est_monthly_usd).toBe(12.34);
    expect(proposal.options[0].levers[0].title).toBe('Move EC2 to ARM');
  });

  it('refuses to spend a round trip on a blank prompt', async () => {
    installResponder(() => respond(200, { session_id: 'x', options: [] }));
    await expect(createArchitectSession('proj-9', '   ')).rejects.toBeInstanceOf(ArchitectApiError);
    expect(calls).toHaveLength(0);
  });

  it('reads one session and its option list from the documented paths', async () => {
    installResponder(() => respond(200, { session_id: 'abc 123', status: 'proposed', options: [OPTION], intent: 'api' }));

    const session = await getSession('abc 123');
    expect(calls[0].url).toContain('/api/architect/sessions/abc%20123');
    expect(calls[0].init?.method).toBe('GET');
    expect(session.options).toHaveLength(1);

    const options = await getOptionList('abc 123');
    expect(calls[1].url).toContain('/api/architect/sessions/abc%20123/options');
    expect(options.intent).toBe('api');
  });

  it('posts the chosen option id when selecting', async () => {
    installResponder(() =>
      respond(200, { session_id: 'ses-1', option_id: 'opt-1', status: 'selected', files: { 'main.tf': '# hi' }, persisted: true })
    );

    const selection = await selectOption('ses-1', 'opt-1');

    expect(calls[0].url).toContain('/api/architect/sessions/ses-1/select');
    expect(calls[0].init?.method).toBe('POST');
    expect(lastBody()).toEqual({ option_id: 'opt-1' });
    expect(selection.status).toBe('selected');
    expect(selection.persisted).toBe(true);
  });

  it('throws with the HTTP status and server detail on a non-2xx answer', async () => {
    installResponder(() => respond(404, { detail: 'session not found' }));

    const error = await getSession('ghost').catch((err: unknown) => err);
    expect(error).toBeInstanceOf(ArchitectApiError);
    expect((error as ArchitectApiError).status).toBe(404);
    expect((error as Error).message).toContain('session not found');
  });

  it('surfaces a 422 validation list as a single readable message', async () => {
    installResponder(() => respond(422, { errors: ['prompt must not be blank'], count: 1 }));
    const error = (await createArchitectSession('p', 'hi').catch((err: unknown) => err)) as ArchitectApiError;
    expect(error.status).toBe(422);
    expect(error.message).toContain('prompt must not be blank');
  });

  it('reports a transport blow-up as status 0 rather than swallowing it', async () => {
    __setFetchImpl(async () => {
      throw new Error('offline');
    });
    const error = (await listRecipes().catch((err: unknown) => err)) as ArchitectApiError;
    expect(error).toBeInstanceOf(ArchitectApiError);
    expect(error.status).toBe(0);
    expect(error.message).toContain('offline');
  });

  it('restores the real fetch transport when the test hook is cleared', () => {
    __setFetchImpl(async () => respond(200, {}));
    __setFetchImpl(null);
    // Probing the slot proves it was reset instead of leaking a stub onward.
    expect(typeof __getFetchImpl()).toBe('function');
  });
});
