// SPDX-License-Identifier: MPL-2.0
/**
 * T2 \u2014 prompt suggestions module: catalog shape pins, local matcher,
 * merge logic, and the never-throws LLM fetch client (cache TTL / LRU cap /
 * in-flight dedupe / abort propagation / timeout ceiling).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { API_BASE } from '../apiBase';
import {
  PROMPT_SUGGESTIONS_PATH,
  STATIC_PROMPT_SUGGESTIONS,
  SUGGESTION_CACHE_TTL_MS,
  SUGGESTION_CATEGORIES,
  SUGGESTION_TIMEOUT_MS,
  fetchPromptSuggestions,
  invalidatePromptSuggestionsCache,
  matchSuggestions,
  mergeSuggestions,
  normalizeSuggestionLabel,
} from '../pipeline/promptSuggestions';
import type { PromptSuggestion } from '../pipeline/promptSuggestions';

const { authHeadersMock } = vi.hoisted(() => ({ authHeadersMock: vi.fn() }));

vi.mock('../services/authHeaders', () => ({
  getAuthHeaders: (...a: unknown[]) => authHeadersMock(...a),
}));

const jsonResponse = (body: unknown, ok = true) => ({
  ok,
  status: ok ? 200 : 500,
  json: async () => body,
});

const okPayload = {
  suggestions: [{ label: 'LLM idea', template: 'Do the thing', category: 'network' }],
  degraded: null,
};

const suggestionRow = (label: string, source?: PromptSuggestion['source']): PromptSuggestion => ({
  label,
  template: `${label} \u2014 template`,
  category: 'mixed',
  ...(source ? { source } : {}),
});

/** Hanging fetch stub that rejects when its signal aborts (llmHealth.test.ts pattern). */
const hangingFetch = () =>
  vi.fn(
    (_url: string, init?: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          const error = new Error('Aborted');
          error.name = 'AbortError';
          reject(error);
        });
      })
  );

beforeEach(() => {
  invalidatePromptSuggestionsCache();
  authHeadersMock.mockReset();
  authHeadersMock.mockReturnValue({
    Authorization: 'Bearer test-token',
    'Content-Type': 'application/json',
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('STATIC_PROMPT_SUGGESTIONS \u2014 catalog shape', () => {
  it('carries exactly 20 entries with unique labels and templates', () => {
    expect(STATIC_PROMPT_SUGGESTIONS).toHaveLength(20);
    const labels = STATIC_PROMPT_SUGGESTIONS.map((entry) => entry.label);
    const templates = STATIC_PROMPT_SUGGESTIONS.map((entry) => entry.template);
    expect(new Set(labels).size).toBe(20);
    expect(new Set(templates).size).toBe(20);
  });

  it('gives every entry a non-empty label/template/category and lowercase keywords', () => {
    for (const entry of STATIC_PROMPT_SUGGESTIONS) {
      expect(entry.label.trim().length).toBeGreaterThan(0);
      expect(entry.template.trim().length).toBeGreaterThan(0);
      expect(SUGGESTION_CATEGORIES).toContain(entry.category);
      expect(entry.keywords.length).toBeGreaterThan(0);
      for (const keyword of entry.keywords) {
        expect(keyword).toBe(keyword.toLowerCase());
        expect(keyword.trim().length).toBeGreaterThan(0);
      }
    }
  });

  it('represents all 8 categories with the expected spread', () => {
    const counts: Record<string, number> = {};
    for (const entry of STATIC_PROMPT_SUGGESTIONS) {
      counts[entry.category] = (counts[entry.category] ?? 0) + 1;
    }
    expect(counts).toEqual({
      network: 4,
      compute: 4,
      storage: 4,
      database: 2,
      security: 3,
      observability: 1,
      'config-mgmt': 1,
      mixed: 1,
    });
  });

  it('marks exactly the three PromptCanvas starter chips as featured', () => {
    // Kept in sync with STARTER_PROMPTS in pipeline/PromptCanvas.tsx (single-source-of-truth pin).
    const STARTER_PROMPTS = [
      'EKS cluster with Redis',
      'VPC with public/private subnets',
      'S3 static site with CloudFront',
    ];
    const featured = STATIC_PROMPT_SUGGESTIONS.filter((entry) => entry.featured === true).map(
      (entry) => entry.label
    );
    expect(featured).toHaveLength(3);
    expect([...featured].sort()).toEqual([...STARTER_PROMPTS].sort());
  });

  it('pins the EKS template verbatim (parasol transcription guard)', () => {
    const eks = STATIC_PROMPT_SUGGESTIONS.find(
      (entry) => entry.id === 'eks-cluster-with-redis'
    );
    expect(eks?.template).toBe(
      'EKS cluster with Redis and install OpenLiteSpeed with Helm and cert-manager in us-west-2'
    );
  });
});

describe('normalizeSuggestionLabel', () => {
  it('lowercases, strips punctuation and collapses whitespace', () => {
    expect(normalizeSuggestionLabel('EKS  Cluster!')).toBe('eks cluster');
    expect(normalizeSuggestionLabel('  VPC + NAT gateways  ')).toBe('vpc nat gateways');
  });
});

describe('matchSuggestions', () => {
  it("returns the two EKS entries for 'eks', tie-broken by catalog order", () => {
    const matches = matchSuggestions('eks');
    expect(matches.slice(0, 2).map((match) => match.label)).toEqual([
      'EKS cluster with Redis',
      'EKS + Fargate profiles',
    ]);
  });

  it("'EKS Cluster!' flows through the punctuation-stripping normalizer end-to-end", () => {
    const matches = matchSuggestions('EKS Cluster!');
    const redisIdx = matches.findIndex((match) => match.label === 'EKS cluster with Redis');
    const fargateIdx = matches.findIndex((match) => match.label === 'EKS + Fargate profiles');
    expect(redisIdx).toBe(0);
    expect(redisIdx).toBeLessThan(fargateIdx);
  });

  it("ranks 'S3 static site with CloudFront' first for 'static site'", () => {
    const matches = matchSuggestions('static site');
    expect(matches[0]?.label).toBe('S3 static site with CloudFront');
  });

  it('matches nothing for empty or punctuation-only queries', () => {
    expect(matchSuggestions('')).toEqual([]);
    expect(matchSuggestions('   ')).toEqual([]);
    expect(matchSuggestions('!!!')).toEqual([]);
  });

  it('honors the limit argument', () => {
    expect(matchSuggestions('eks', 2)).toHaveLength(2);
  });

  it('returns [] for nonsense queries', () => {
    expect(matchSuggestions('zzzqqx')).toEqual([]);
  });

  it('is deterministic across repeated calls', () => {
    expect(matchSuggestions('cluster')).toEqual(matchSuggestions('cluster'));
  });
});

describe('mergeSuggestions', () => {
  it('puts LLM rows before local fills', () => {
    const merged = mergeSuggestions(
      [suggestionRow('L1', 'llm'), suggestionRow('L2', 'llm')],
      [suggestionRow('X1', 'local')]
    );
    expect(merged.map((row) => row.label)).toEqual(['L1', 'L2', 'X1']);
  });

  it('dedupes cross-source rows by normalized label, keeping the LLM variant', () => {
    const llm = [suggestionRow('EKS Cluster with Redis!', 'llm')];
    const local = [suggestionRow('eks cluster with redis', 'local'), suggestionRow('Other', 'local')];
    const merged = mergeSuggestions(llm, local);
    expect(merged).toHaveLength(2);
    expect(merged[0]?.label).toBe('EKS Cluster with Redis!');
  });

  it('caps at limit with LLM rows first (3 llm + 5 local, limit 4)', () => {
    const llm = ['A', 'B', 'C'].map((label) => suggestionRow(label, 'llm'));
    const local = ['D', 'E', 'F', 'G', 'H'].map((label) => suggestionRow(label, 'local'));
    const merged = mergeSuggestions(llm, local, 4);
    expect(merged.map((row) => row.label)).toEqual(['A', 'B', 'C', 'D']);
  });

  it('drops within-list duplicates', () => {
    const merged = mergeSuggestions(
      [suggestionRow('Same'), suggestionRow('same!')],
      [suggestionRow('Fresh')]
    );
    expect(merged.map((row) => row.label)).toEqual(['Same', 'Fresh']);
  });

  it('returns [] for empty inputs and for limit <= 0', () => {
    expect(mergeSuggestions([], [])).toEqual([]);
    expect(mergeSuggestions([suggestionRow('A')], [], 0)).toEqual([]);
    expect(mergeSuggestions([suggestionRow('A')], [], -1)).toEqual([]);
  });
});

describe('fetchPromptSuggestions', () => {
  it('posts the snake_case wire contract and parses a well-formed success payload', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => jsonResponse(okPayload));
    vi.stubGlobal('fetch', fetchMock);

    const result = await fetchPromptSuggestions('deploy a vpc', {
      projectId: 'proj-1',
      modelConfigId: 'mc-1',
    });

    expect(result).toEqual(okPayload);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const url = fetchMock.mock.calls[0]?.[0];
    const init = fetchMock.mock.calls[0]?.[1];
    expect(url).toBe(`${API_BASE}${PROMPT_SUGGESTIONS_PATH}`);
    expect(init?.method).toBe('POST');
    expect(init?.headers).toMatchObject({
      Accept: 'application/json',
      Authorization: 'Bearer test-token',
      'Content-Type': 'application/json',
    });
    expect(JSON.parse(String(init?.body))).toEqual({
      prompt: 'deploy a vpc',
      project_id: 'proj-1',
      model_config_id: 'mc-1',
    });
  });

  it('omits undefined optional wire fields', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => jsonResponse(okPayload));
    vi.stubGlobal('fetch', fetchMock);

    await fetchPromptSuggestions('deploy a vpc');

    const body = JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body)) as Record<string, unknown>;
    expect(Object.keys(body)).toEqual(['prompt']);
  });

  it('truncates a 600-char prompt to 500 chars on the wire', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => jsonResponse(okPayload));
    vi.stubGlobal('fetch', fetchMock);

    await fetchPromptSuggestions('x'.repeat(600));

    const body = JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body)) as { prompt: string };
    expect(body.prompt).toHaveLength(500);
  });

  it('returns null for a `{}` body (existing-suite stub constraint)', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({})));
    expect(await fetchPromptSuggestions('anything')).toBeNull();
  });

  it('returns null for a non-JSON body', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        status: 200,
        json: async () => {
          throw new SyntaxError('Unexpected token <');
        },
      }))
    );
    expect(await fetchPromptSuggestions('anything')).toBeNull();
  });

  it('returns null for an HTTP 500', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ detail: 'boom' }, false)));
    expect(await fetchPromptSuggestions('anything')).toBeNull();
  });

  it('returns null when the transport rejects', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('Failed to fetch');
      })
    );
    expect(await fetchPromptSuggestions('anything')).toBeNull();
  });

  it('passes degraded reasons through instead of returning null', async () => {
    const payload = { suggestions: [], degraded: 'no_model_config' };
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(payload)));
    const result = await fetchPromptSuggestions('anything');
    expect(result).toEqual(payload);
    expect(result).not.toBeNull();
  });

  it('filters garbage items but keeps valid ones', async () => {
    const payload = {
      suggestions: [
        { label: '', template: 'x', category: 'network' },
        { label: 'Valid one', template: 'y', category: 'network' },
        { label: 'Bad category', template: 'z', category: 'bogus' },
        'not-an-object',
      ],
      degraded: null,
    };
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(payload)));
    const result = await fetchPromptSuggestions('anything');
    expect(result?.suggestions).toEqual([{ label: 'Valid one', template: 'y', category: 'network' }]);
  });

  it('returns a non-null empty result when every item is garbage', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => jsonResponse({ suggestions: ['junk'], degraded: 'malformed_json' }))
    );
    const result = await fetchPromptSuggestions('anything');
    expect(result).toEqual({ suggestions: [], degraded: 'malformed_json' });
  });

  it('returns null without fetching when signed out', async () => {
    authHeadersMock.mockImplementation(() => {
      throw new Error('User not authenticated');
    });
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    expect(await fetchPromptSuggestions('anything')).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('returns null without fetching for empty or whitespace-only prompts', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    expect(await fetchPromptSuggestions('')).toBeNull();
    expect(await fetchPromptSuggestions('   ')).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('serves cache hits under the normalized key and refetches for different prompts', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => jsonResponse(okPayload));
    vi.stubGlobal('fetch', fetchMock);

    await fetchPromptSuggestions('eks cluster');
    await fetchPromptSuggestions('eks cluster');
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Normalized-equivalent query shares the cache key.
    await fetchPromptSuggestions('EKS  Cluster!');
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await fetchPromptSuggestions('something else');
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('keys the cache on query AND preferences — pref changes miss, normalized equivalents hit', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => jsonResponse(okPayload));
    vi.stubGlobal('fetch', fetchMock);

    await fetchPromptSuggestions('eks cluster', { provider: 'aws', cmTool: 'none' });
    await fetchPromptSuggestions('eks cluster', { provider: 'aws', cmTool: 'none' });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Provider differs -> different persona -> miss.
    await fetchPromptSuggestions('eks cluster', { provider: 'gcp', cmTool: 'none' });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // Normalization-equivalent query AND prefs share the entry.
    await fetchPromptSuggestions('EKS  Cluster!', { provider: 'AWS', cmTool: ' NONE ' });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // cm_tool differs -> miss.
    await fetchPromptSuggestions('eks cluster', { provider: 'aws', cmTool: 'ansible' });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('posts provider/cm_tool/output_type hints in snake_case when given', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => jsonResponse(okPayload));
    vi.stubGlobal('fetch', fetchMock);

    await fetchPromptSuggestions('deploy a vpc', {
      provider: 'gcp',
      cmTool: 'puppet',
      outputType: 'docker',
    });

    const body = JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body)) as Record<string, unknown>;
    expect(body.prompt).toBe('deploy a vpc');
    expect(body.provider).toBe('gcp');
    expect(body.cm_tool).toBe('puppet');
    expect(body.output_type).toBe('docker');
  });

  it('does not cache null results \u2014 a retry after failure refetches', async () => {
    const fetchMock = vi.fn(async () => jsonResponse({}));
    vi.stubGlobal('fetch', fetchMock);

    expect(await fetchPromptSuggestions('flaky prompt')).toBeNull();
    expect(await fetchPromptSuggestions('flaky prompt')).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('expires the cache entry once the TTL has elapsed', async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => jsonResponse(okPayload));
    vi.stubGlobal('fetch', fetchMock);

    await fetchPromptSuggestions('ttl probe');
    await fetchPromptSuggestions('ttl probe');
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(SUGGESTION_CACHE_TTL_MS + 1);
    await fetchPromptSuggestions('ttl probe');
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('shares one in-flight request between concurrent identical callers', async () => {
    const resolvers: Array<(value: unknown) => void> = [];
    const fetchMock = vi.fn(
      (_url: string, _init?: RequestInit) =>
        new Promise((resolve) => {
          resolvers.push(resolve);
        })
    );
    vi.stubGlobal('fetch', fetchMock);

    const first = fetchPromptSuggestions('eks cluster');
    const second = fetchPromptSuggestions('eks cluster');
    resolvers.forEach((resolve) => resolve(jsonResponse(okPayload)));
    const [a, b] = await Promise.all([first, second]);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(a).toEqual(okPayload);
    expect(b).toEqual(okPayload);
  });

  it('evicts the oldest entry once the LRU cap (20) is exceeded', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => jsonResponse(okPayload));
    vi.stubGlobal('fetch', fetchMock);

    for (let i = 1; i <= 21; i++) {
      await fetchPromptSuggestions(`prompt ${i}`);
    }
    expect(fetchMock).toHaveBeenCalledTimes(21);

    // Prompt #1 was evicted when #21 landed \u2014 re-querying it must refetch.
    await fetchPromptSuggestions('prompt 1');
    expect(fetchMock).toHaveBeenCalledTimes(22);
  });

  it('propagates a caller abort to the request and resolves null', async () => {
    const fetchMock = hangingFetch();
    vi.stubGlobal('fetch', fetchMock);

    const controller = new AbortController();
    const pending = fetchPromptSuggestions('hang please', { signal: controller.signal });
    controller.abort();

    expect(await pending).toBeNull();
    const init = fetchMock.mock.calls[0]?.[1];
    expect(init?.signal?.aborted).toBe(true);
  });

  it('returns null without fetching for a pre-aborted signal', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const controller = new AbortController();
    controller.abort();

    expect(await fetchPromptSuggestions('anything', { signal: controller.signal })).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('enforces the 9s ceiling against a hung request', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('fetch', hangingFetch());

    const pending = fetchPromptSuggestions('slow one');
    await vi.advanceTimersByTimeAsync(SUGGESTION_TIMEOUT_MS + 10);

    expect(await pending).toBeNull();
  });
});
