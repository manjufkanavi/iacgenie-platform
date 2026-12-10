// SPDX-License-Identifier: MPL-2.0
/**
 * U1.2 — provider reachability probe.
 * Pins the honesty contract: healthy answers are green, transport failures are
 * RED with actionable copy, and the 60s cache prevents probe storms.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  DEFAULT_LOCAL_LLM_BASE_URL,
  HEALTH_CACHE_TTL_MS,
  PROBE_TIMEOUT_MS,
  buildProbeUrl,
  invalidateHealthCache,
  normalizeLlmBaseUrl,
  probeModelHealth,
} from '../services/llmHealth';

const okResponse = (status = 200) => ({ ok: status < 400, status });

describe('services/llmHealth — probeModelHealth', () => {
  beforeEach(() => {
    invalidateHealthCache();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('documents the default local endpoint and builds the /models probe URL', () => {
    expect(DEFAULT_LOCAL_LLM_BASE_URL).toBe('http://127.0.0.1:8000/v1');
    expect(buildProbeUrl()).toBe('http://127.0.0.1:8000/v1/models');
    expect(normalizeLlmBaseUrl('https://proxy.local/v1/chat/completions')).toBe('https://proxy.local/v1');
    expect(normalizeLlmBaseUrl('http://host:9000/v1///')).toBe('http://host:9000/v1');
  });

  it('reports ok with a latency figure when the provider answers', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => okResponse(200));
    vi.stubGlobal('fetch', fetchMock);

    const result = await probeModelHealth('http://127.0.0.1:8000/v1', 'llama3');

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0][0])).toBe('http://127.0.0.1:8000/v1/models');
    expect(result.ok).toBe(true);
    expect(typeof result.latencyMs).toBe('number');
    expect(result.latencyMs!).toBeGreaterThanOrEqual(0);
    expect(result.detail).toContain('127.0.0.1:8000');
    expect(result.statusCode).toBe(200);
  });

  it('treats a refusal from a live server as reachable but says so', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => okResponse(401)));

    const result = await probeModelHealth('http://127.0.0.1:8000/v1');

    expect(result.ok).toBe(true);
    expect(result.detail).toContain('HTTP 401');
  });

  it('reports unreachable with actionable copy when the transport dies', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('Failed to fetch');
      })
    );

    const result = await probeModelHealth('http://127.0.0.1:8000/v1');

    expect(result.ok).toBe(false);
    expect(result.detail).toMatch(/cannot reach/i);
    expect(result.detail).toContain('http://127.0.0.1:8000/v1/models');
    expect(result.statusCode).toBeNull();
  });

  it('reports unhealthy providers (5xx) as not ok', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => okResponse(503)));

    const result = await probeModelHealth();

    expect(result.ok).toBe(false);
    expect(result.detail).toContain('HTTP 503');
  });

  it('aborts a hung probe instead of hanging the UI', async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(
      (_url: string, init?: RequestInit) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => {
            const error = new Error('Aborted');
            error.name = 'AbortError';
            reject(error);
          });
        })
    );
    vi.stubGlobal('fetch', fetchMock);

    const probe = probeModelHealth('http://127.0.0.1:8000/v1');
    await vi.advanceTimersByTimeAsync(PROBE_TIMEOUT_MS + 10);
    const result = await probe;

    expect(result.ok).toBe(false);
    expect(result.detail).toMatch(/timed out/i);
  });

  it('caches the verdict for the TTL and re-probes only after invalidation', async () => {
    const fetchMock = vi.fn(async () => okResponse(200));
    vi.stubGlobal('fetch', fetchMock);

    await probeModelHealth('http://127.0.0.1:8000/v1');
    await probeModelHealth('http://127.0.0.1:8000/v1');
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // A different target is a different question — no cache sharing.
    await probeModelHealth('http://127.0.0.1:9000/v1');
    expect(fetchMock).toHaveBeenCalledTimes(2);

    invalidateHealthCache();
    await probeModelHealth('http://127.0.0.1:8000/v1');
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('shares one in-flight probe between simultaneous callers', async () => {
    const resolvers: Array<(value: Response) => void> = [];
    const fetchMock = vi.fn(
      (_url: string, _init?: RequestInit) =>
        new Promise<Response>((resolve) => {
          resolvers.push(resolve);
        })
    );
    vi.stubGlobal('fetch', fetchMock);

    const first = probeModelHealth('http://127.0.0.1:8000/v1');
    const second = probeModelHealth('http://127.0.0.1:8000/v1');
    resolvers.forEach((resolve) => resolve(okResponse(200) as unknown as Response));
    await Promise.all([first, second]);

    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('expires the cache entry once the TTL has elapsed', async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(async () => okResponse(200));
    vi.stubGlobal('fetch', fetchMock);

    await probeModelHealth();
    await vi.advanceTimersByTimeAsync(HEALTH_CACHE_TTL_MS + 1);
    await probeModelHealth();

    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
