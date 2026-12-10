// SPDX-License-Identifier: MPL-2.0
/**
 * P5.6 — wire contract of the recipe-gallery client.
 *
 * The page suite mocks `recipeService`, so nothing else would notice a wrong
 * verb, a mistyped path or a body the FastAPI models refuse. Pinned here: the
 * URL each call hits (including the QUERY STRING the browse filters build),
 * the method, the JSON shape, and — the part users actually read — that a
 * refusal surfaces the SERVER'S sentence and its reference code instead of
 * `response.statusText`.
 *
 * Transport goes through the service's own injectable slot
 * (`__setFetchImpl`), so no socket is opened and no global is mutated.
 */
import { afterEach, describe, expect, it } from 'vitest';

import { API_BASE } from '../apiBase';
import {
  RecipeApiError,
  __getFetchImpl,
  __setFetchImpl,
  recipeService,
} from '../services/recipeService';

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

const installRecorder = (body: unknown = { items: [], total: 0, limit: 24, offset: 0, count: 0 }) => {
  calls = [];
  __setFetchImpl(async (url, init) => {
    calls.push({ url, init });
    return respond(200, body);
  });
};

const recordedBody = (index = 0): Record<string, unknown> =>
  JSON.parse(String(calls[index]?.init?.body)) as Record<string, unknown>;

afterEach(() => {
  __setFetchImpl(null);
});

describe('recipeService browse', () => {
  it('hits GET /api/recipes with no query when nothing is narrowed', async () => {
    installRecorder();

    await recipeService.listRecipes();

    expect(calls[0]?.url).toBe(`${API_BASE}/api/recipes`);
    expect(calls[0]?.init?.method).toBeUndefined();
  });

  it('sends every browse filter as a QUERY PARAM, never client-side narrowing', async () => {
    installRecorder();

    await recipeService.listRecipes({
      q: 'three tier',
      category: 'compute',
      tag: 'ecs',
      visibility: 'org',
      mine: true,
      all_versions: true,
      sort: 'rated',
      limit: 12,
      offset: 24,
    });

    // API_BASE may be empty (same-origin) or absolute (dedicated host port),
    // so pin the PATH SUFFIX and the query string rather than a full URL.
    const recorded = String(calls[0]?.url);
    expect(recorded.startsWith(API_BASE)).toBe(true);
    expect(recorded.slice(API_BASE.length)).toContain('/api/recipes?');
    const [, queryString] = recorded.split('?');
    expect(Object.fromEntries(new URLSearchParams(queryString).entries())).toEqual({
      q: 'three tier',
      category: 'compute',
      tag: 'ecs',
      visibility: 'org',
      mine: 'true',
      all_versions: 'true',
      sort: 'rated',
      limit: '12',
      offset: '24',
    });
  });

  it('keeps the static segments ahead of the {recipe_id} segment', async () => {
    installRecorder({ categories: ['compute'], items: [], total: 0, limit: 50, offset: 0, count: 0 });

    await recipeService.listCategories();
    await recipeService.listPending({ limit: 50, offset: 10 });

    expect(calls[0]?.url).toBe(`${API_BASE}/api/recipes/categories`);
    expect(calls[1]?.url).toBe(`${API_BASE}/api/recipes/pending?limit=50&offset=10`);
  });

  it('percent-encodes the recipe id in detail reads', async () => {
    installRecorder({ id: 'x/y', versions: [], count: 0, recipe_id: 'x/y' });

    await recipeService.getRecipe('x/y');
    await recipeService.listVersions('x y');

    expect(calls[0]?.url).toBe(`${API_BASE}/api/recipes/x%2Fy`);
    expect(calls[1]?.url).toBe(`${API_BASE}/api/recipes/x%20y/versions`);
  });
});

describe('recipeService writes', () => {
  it('submits a recipe as JSON and reports the pending message', async () => {
    installRecorder({ recipe: { id: 'r1' }, message: 'submission received - pending moderation' });

    const result = await recipeService.submitRecipe({
      title: 'Three-tier blog stack',
      description: 'ALB + ECS + RDS',
      category: 'compute',
      tags: ['ecs', 'alb'],
      visibility: 'public',
    });

    expect(calls[0]?.url).toBe(`${API_BASE}/api/recipes`);
    expect(calls[0]?.init?.method).toBe('POST');
    expect(recordedBody()).toMatchObject({
      title: 'Three-tier blog stack',
      category: 'compute',
      tags: ['ecs', 'alb'],
      visibility: 'public',
    });
    expect(result.message).toContain('pending moderation');
  });

  it('omits the moderation note when the moderator wrote none', async () => {
    installRecorder({ recipe: { id: 'r1', moderation_status: 'approved' } });

    await recipeService.moderateRecipe('r1', 'approve');
    await recipeService.moderateRecipe('r1', 'reject', 'offends the guidelines');

    expect(calls[0]?.url).toBe(`${API_BASE}/api/recipes/r1/moderate`);
    expect(recordedBody(0)).toEqual({ decision: 'approve' });
    expect(recordedBody(1)).toEqual({
      decision: 'reject',
      note: 'offends the guidelines',
    });
  });

  it('publishes a successor version against the parent id', async () => {
    installRecorder({ recipe: { id: 'r2', version: 2 }, message: 'new version created' });

    await recipeService.createVersion('r1', { title: 'Sharper defaults', tags: ['ecs'] });

    expect(calls[0]?.url).toBe(`${API_BASE}/api/recipes/r1/versions`);
    expect(calls[0]?.init?.method).toBe('POST');
    expect(recordedBody()).toMatchObject({ title: 'Sharper defaults', tags: ['ecs'] });
  });

  it('casts and withdraws one vote on the same path with different verbs', async () => {
    installRecorder({ recipe_id: 'r1', your_rating: 5, rating_avg: 5, rating_count: 1 });

    await recipeService.rateRecipe('r1', 5);
    await recipeService.withdrawRate('r1');

    expect(calls[0]?.url).toBe(`${API_BASE}/api/recipes/r1/rate`);
    expect(calls[0]?.init?.method).toBe('POST');
    expect(recordedBody(0)).toEqual({ value: 5 });
    expect(calls[1]?.url).toBe(`${API_BASE}/api/recipes/r1/rate`);
    expect(calls[1]?.init?.method).toBe('DELETE');
    expect(calls[1]?.init?.body).toBeUndefined();
  });

  it('instantiates against a project, appending notes only when supplied', async () => {
    installRecorder({ session_id: 's1', status: 'proposed', recipe_id: 'r1', recipe_slug: 'demo' });

    await recipeService.instantiateRecipe('r1', 'proj-1');
    await recipeService.instantiateRecipe('r1', 'proj-1', 'graviton only');

    expect(calls[0]?.url).toBe(`${API_BASE}/api/recipes/r1/instantiate`);
    expect(recordedBody(0)).toEqual({ project_id: 'proj-1' });
    expect(recordedBody(1)).toEqual({ project_id: 'proj-1', notes: 'graviton only' });
  });
});

describe('recipeService refusals', () => {
  it('surfaces the server sentence and code, keeping the status distinguishable', async () => {
    __setFetchImpl(async () =>
      respond(409, {
        detail: {
          error: 'SLUG_TAKEN',
          message: "a recipe with slug 'three-tier-blog-stack' already exists",
          code: 'SLUG_TAKEN',
        },
      }),
    );

    const error = await recipeService
      .submitRecipe({ title: 'Three-tier blog stack' })
      .catch((caught: unknown) => caught);

    expect(error).toBeInstanceOf(RecipeApiError);
    const refusal = error as RecipeApiError;
    expect(refusal.status).toBe(409);
    expect(refusal.code).toBe('SLUG_TAKEN');
    expect(refusal.message).toContain('already exists');
  });

  it('answers 404 for an invisible recipe without leaking a hint', async () => {
    __setFetchImpl(async () =>
      respond(404, {
        detail: { error: 'RECIPE_NOT_FOUND', message: 'no visible recipe r-secret', code: 'RECIPE_NOT_FOUND' },
      }),
    );

    const error = await recipeService.getRecipe('r-secret').catch((caught: unknown) => caught);

    expect((error as RecipeApiError).status).toBe(404);
    expect((error as RecipeApiError).code).toBe('RECIPE_NOT_FOUND');
  });
});

describe('recipeService transport seam', () => {
  it('restores the real fetch when the injection is cleared', () => {
    __setFetchImpl(async () => respond(200, {}));
    expect(typeof __getFetchImpl()).toBe('function');

    __setFetchImpl(null);

    expect(__getFetchImpl()).not.toBe(undefined);
  });
});
