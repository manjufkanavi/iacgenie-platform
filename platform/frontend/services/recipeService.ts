// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for the Recipe Gallery endpoints (EVOLUTION-PLAN P5.6).
 *
 * Contract consumed here (implemented server-side by `routers/recipe_gallery.py`):
 *   GET    /api/recipes                        -> { items, total, limit, offset, count }
 *   GET    /api/recipes/categories             -> { categories: string[] }
 *   GET    /api/recipes/pending                -> moderation queue (admin)
 *   POST   /api/recipes                        -> { recipe, message }        (201)
 *   GET    /api/recipes/<id>                   -> recipe detail (+ my_rating)
 *   POST   /api/recipes/<id>/moderate          -> { recipe }                 (admin)
 *   POST   /api/recipes/<id>/versions          -> { recipe, message }        (201)
 *   GET    /api/recipes/<id>/versions          -> { recipe_id, versions, count }
 *   POST   /api/recipes/<id>/rate              -> { your_rating, rating_avg, rating_count }
 *   DELETE /api/recipes/<id>/rate              -> { removed, rating_avg, rating_count }
 *   POST   /api/recipes/<id>/instantiate       -> architect session proposal
 *
 * HOUSE RULES OBSERVED HERE (same as architectService.ts)
 * -------------------------------------------------------
 * - Base URL comes from the shared `apiBase` helper; nothing hardcodes a host.
 * - Bearer headers ride along via `authHeaders.getAuthHeaders`, looked up
 *   DEFENSIVELY so an unauthenticated module import (unit tests included)
 *   never explodes during evaluation.
 * - Non-2xx throws {@link RecipeApiError} carrying `status` AND the server's
 *   coded `detail` envelope, so callers can tell 404 (gone/secret) from 409
 *   (slug taken / wrong moderation state) from 403 (floor).
 * - EVERY call funnels through the module-private `http` slot; tests swap it
 *   with `__setFetchImpl` and assert URLs/verbs/bodies without sockets.
 */
import { API_BASE } from '../apiBase';
import { getAuthHeaders } from './authHeaders';

// ---------------------------------------------------------------------------
// Transport seam (injectable so tests never touch the network)
// ---------------------------------------------------------------------------

export type HttpCall = (url: string, init?: RequestInit) => Promise<Response>;

const safeAuthHeaders = (): Record<string, string> => {
  try {
    return getAuthHeaders();
  } catch (err) {
    console.debug('[recipe-service] no usable auth token:', err);
    return {};
  }
};

const defaultHttp: HttpCall = (url, init) =>
  fetch(url, {
    ...init,
    headers: { ...safeAuthHeaders(), ...((init?.headers as Record<string, string>) || {}) },
  });

let httpImpl: HttpCall = defaultHttp;

/** Swap the transport (test hook). Null/undefined restores the real fetch. */
export function __setFetchImpl(impl: HttpCall | null | undefined): void {
  httpImpl = impl || defaultHttp;
}

/** Read back the active transport (lets a test prove restoration). */
export function __getFetchImpl(): HttpCall {
  return httpImpl;
}

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

/** Failure carrying the HTTP status and, when the server sent one, its code. */
export class RecipeApiError extends Error {
  readonly status: number;
  readonly code: string | null;

  constructor(message: string, status: number, code: string | null = null) {
    super(message);
    this.name = 'RecipeApiError';
    this.status = status;
    this.code = code;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await httpImpl(`${API_BASE}${path}`, init);
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    // Server errors ride the house envelope: {detail: {error,message,code}}.
    const detail = (body as { detail?: unknown } | null)?.detail;
    const code =
      detail && typeof detail === 'object' && 'code' in detail
        ? String((detail as { code?: unknown }).code ?? '') || null
        : null;
    const message =
      detail && typeof detail === 'object' && 'message' in detail
        ? String((detail as { message?: unknown }).message ?? response.statusText)
        : response.statusText || `HTTP ${response.status}`;
    throw new RecipeApiError(message, response.status, code);
  }
  return body as T;
}

const jsonInit = (method: string, payload?: unknown): RequestInit => ({
  method,
  headers: { 'Content-Type': 'application/json' },
  body: payload === undefined ? undefined : JSON.stringify(payload),
});

// ---------------------------------------------------------------------------
// Types (mirror routers/recipe_gallery.py serializers)
// ---------------------------------------------------------------------------

export type RecipeVisibility = 'private' | 'org' | 'public';
export type ModerationStatus = 'pending' | 'approved' | 'rejected';

export interface GalleryRecipe {
  id: string;
  slug: string;
  title: string;
  description: string | null;
  intent_class: string;
  category: string | null;
  tags: string[];
  visibility: RecipeVisibility;
  moderation_status: ModerationStatus;
  submitted_by: string | null;
  version: number;
  parent_recipe_id: string | null;
  rating_avg: number;
  rating_count: number;
  is_active: boolean;
  created_at: string | null;
}

export interface RecipeDetail extends GalleryRecipe {
  param_schema: Record<string, unknown> | null;
  variants: unknown[] | null;
  moderated_at: string | null;
  moderated_by: string | null;
  my_rating: number | null;
}

export interface GalleryListResponse {
  items: GalleryRecipe[];
  total: number;
  limit: number;
  offset: number;
  count: number;
}

export interface GalleryQuery {
  q?: string;
  category?: string;
  tag?: string;
  visibility?: RecipeVisibility;
  mine?: boolean;
  all_versions?: boolean;
  sort?: 'recent' | 'rated' | 'title';
  limit?: number;
  offset?: number;
}

export interface SubmitRecipeInput {
  title: string;
  description?: string;
  slug?: string;
  category?: string;
  tags?: string[];
  visibility?: RecipeVisibility;
}

export interface InstantiateResult {
  session_id: string;
  status: string;
  recipe_id: string;
  recipe_slug: string;
  options?: unknown[];
  persisted?: boolean;
  [extra: string]: unknown;
}

// ---------------------------------------------------------------------------
// API
// ---------------------------------------------------------------------------

function toQueryString(query: GalleryQuery): string {
  const params = new URLSearchParams();
  if (query.q) params.set('q', query.q);
  if (query.category) params.set('category', query.category);
  if (query.tag) params.set('tag', query.tag);
  if (query.visibility) params.set('visibility', query.visibility);
  if (query.mine) params.set('mine', 'true');
  if (query.all_versions) params.set('all_versions', 'true');
  if (query.sort) params.set('sort', query.sort);
  if (typeof query.limit === 'number') params.set('limit', String(query.limit));
  if (typeof query.offset === 'number') params.set('offset', String(query.offset));
  const qs = params.toString();
  return qs ? `?${qs}` : '';
}

export const recipeService = {
  listRecipes(query: GalleryQuery = {}): Promise<GalleryListResponse> {
    return request<GalleryListResponse>(`/api/recipes${toQueryString(query)}`);
  },

  listCategories(): Promise<{ categories: string[] }> {
    return request<{ categories: string[] }>('/api/recipes/categories');
  },

  listPending(query: { limit?: number; offset?: number } = {}): Promise<GalleryListResponse> {
    const params = new URLSearchParams();
    if (typeof query.limit === 'number') params.set('limit', String(query.limit));
    if (typeof query.offset === 'number') params.set('offset', String(query.offset));
    const qs = params.toString();
    return request<GalleryListResponse>(`/api/recipes/pending${qs ? `?${qs}` : ''}`);
  },

  getRecipe(recipeId: string): Promise<RecipeDetail> {
    return request<RecipeDetail>(`/api/recipes/${encodeURIComponent(recipeId)}`);
  },

  submitRecipe(input: SubmitRecipeInput): Promise<{ recipe: RecipeDetail; message: string }> {
    return request(`/api/recipes`, jsonInit('POST', input));
  },

  moderateRecipe(
    recipeId: string,
    decision: 'approve' | 'reject',
    note?: string,
  ): Promise<{ recipe: RecipeDetail }> {
    return request(
      `/api/recipes/${encodeURIComponent(recipeId)}/moderate`,
      jsonInit('POST', note ? { decision, note } : { decision }),
    );
  },

  createVersion(
    recipeId: string,
    overrides: Partial<SubmitRecipeInput> & { tags?: string[] },
  ): Promise<{ recipe: RecipeDetail; message: string }> {
    return request(
      `/api/recipes/${encodeURIComponent(recipeId)}/versions`,
      jsonInit('POST', overrides),
    );
  },

  listVersions(recipeId: string): Promise<{ recipe_id: string; versions: Array<GalleryRecipe & { relation: string }>; count: number }> {
    return request(`/api/recipes/${encodeURIComponent(recipeId)}/versions`);
  },

  rateRecipe(recipeId: string, value: number): Promise<{ recipe_id: string; your_rating: number; rating_avg: number; rating_count: number }> {
    return request(`/api/recipes/${encodeURIComponent(recipeId)}/rate`, jsonInit('POST', { value }));
  },

  withdrawRate(recipeId: string): Promise<{ recipe_id: string; removed: boolean; rating_avg: number; rating_count: number }> {
    return request(`/api/recipes/${encodeURIComponent(recipeId)}/rate`, jsonInit('DELETE'));
  },

  instantiateRecipe(
    recipeId: string,
    projectId: string,
    notes?: string,
  ): Promise<InstantiateResult> {
    return request(
      `/api/recipes/${encodeURIComponent(recipeId)}/instantiate`,
      jsonInit('POST', notes ? { project_id: projectId, notes } : { project_id: projectId }),
    );
  },
};

export default recipeService;
