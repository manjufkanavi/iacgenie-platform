// SPDX-License-Identifier: MPL-2.0
/**
 * LLM reachability probe — EVOLUTION-PLAN §5 U1.2.
 *
 * WHY THIS ENDPOINT
 *   The frontend has no first-class "is my provider alive" backend route: the
 *   least invasive READ-ONLY surface that talks to the configured provider is
 *   the OpenAI-compatible model listing (`GET <baseUrl>/models`), which is also
 *   exactly what ModelConfigPanel already calls to auto-detect local models.
 *   Everything else under /api mutates state or demands a project id, so we
 *   probe the provider directly and translate transport pain into human copy.
 *
 * HONESTY RULES
 *   - A transport failure, timeout or 5xx is reported as `ok: false`. We never
 *     invent a green light.
 *   - A reachable-but-refusing answer (401/403/404) is `ok: true` WITH the
 *     status spelled out in `detail`: the server answered, the credentials or
 *     the route are the problem, not the network. Blocking generation on that
 *     distinction would be a lie in the other direction.
 *   - Results are cached for 60s so the pill, the wizard and the pre-flight
 *     share one probe instead of triple-probing on every keystroke.
 */

/** Documented default when the user has not configured a provider yet. */
export const DEFAULT_LOCAL_LLM_BASE_URL = 'http://127.0.0.1:8000/v1';

/** Cached-probe lifetime (ms). */
export const HEALTH_CACHE_TTL_MS = 60_000;

/** Hard ceiling on a single probe (ms) — the UI must never hang on this. */
export const PROBE_TIMEOUT_MS = 4_000;

export interface ModelHealthResult {
  ok: boolean;
  latencyMs: number | null;
  detail: string;
  /** Present when the provider actually answered with an HTTP status. */
  statusCode?: number | null;
  /** Absolute URL that was probed. */
  url?: string;
}

interface CacheEntry {
  expiresAt: number;
  result: ModelHealthResult;
}

const cache = new Map<string, CacheEntry>();
const inFlight = new Map<string, Promise<ModelHealthResult>>();

/** Strips trailing slashes and any `/chat/completions` tail down to a base. */
export function normalizeLlmBaseUrl(baseUrl?: string | null): string {
  const raw = (baseUrl && baseUrl.trim()) || DEFAULT_LOCAL_LLM_BASE_URL;
  return raw.replace(/\/chat\/completions\/?$/i, '').replace(/\/+$/, '');
}

/** Builds the concrete probe URL for a base URL (defaults documented above). */
export function buildProbeUrl(baseUrl?: string | null): string {
  return `${normalizeLlmBaseUrl(baseUrl)}/models`;
}

export function invalidateHealthCache(): void {
  cache.clear();
  inFlight.clear();
}

const now = (): number =>
  typeof performance !== 'undefined' && typeof performance.now === 'function'
    ? performance.now()
    : Date.now();

const elapsedSince = (startedAt: number): number => Math.max(0, Math.round(now() - startedAt));

/** Turns a raw transport exception into copy a human can act on. */
function describeTransportFailure(error: unknown, url: string): string {
  const name = error instanceof Error ? error.name : '';
  if (name === 'AbortError' || name === 'TimeoutError') {
    return `Timed out after ${PROBE_TIMEOUT_MS / 1000}s waiting for ${url}`;
  }
  return `Cannot reach ${url} — connection refused or blocked (start the local model server, or pick another model)`;
}

async function runProbe(url: string, model?: string): Promise<ModelHealthResult> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS);
  const startedAt = now();

  try {
    const response = await fetch(url, {
      method: 'GET',
      headers: { Accept: 'application/json' },
      signal: controller.signal,
    });
    const latencyMs = elapsedSince(startedAt);
    const statusCode = typeof response?.status === 'number' ? response.status : null;

    if (statusCode !== null && statusCode >= 500) {
      return {
        ok: false,
        latencyMs,
        detail: `${url} answered HTTP ${statusCode} — the provider is up but unhealthy`,
        statusCode,
        url,
      };
    }

    const suffix = statusCode === null ? '' : ` (HTTP ${statusCode})`;
    const modelNote = model ? ` · model ${model}` : '';
    return {
      ok: true,
      latencyMs,
      detail: `Reached ${url} in ${latencyMs}ms${suffix}${modelNote}`,
      statusCode,
      url,
    };
  } catch (error) {
    return {
      ok: false,
      latencyMs: elapsedSince(startedAt),
      detail: describeTransportFailure(error, url),
      statusCode: null,
      url,
    };
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Probes provider reachability. Cached for {@link HEALTH_CACHE_TTL_MS}; concurrent
 * callers for the same target share one in-flight request.
 */
export async function probeModelHealth(
  baseUrl?: string | null,
  model?: string | null
): Promise<ModelHealthResult> {
  const url = buildProbeUrl(baseUrl);
  const key = `${url}|${model || ''}`;

  const hit = cache.get(key);
  if (hit && hit.expiresAt > Date.now()) return hit.result;

  const pending = inFlight.get(key);
  if (pending) return pending;

  const probe = runProbe(url, model || undefined)
    .then((result) => {
      cache.set(key, { expiresAt: Date.now() + HEALTH_CACHE_TTL_MS, result });
      return result;
    })
    .finally(() => {
      inFlight.delete(key);
    });

  inFlight.set(key, probe);
  return probe;
}

/** Convenience for UI copy: the endpoint a probe would hit by default. */
export function getDefaultLlmEndpoint(): string {
  return DEFAULT_LOCAL_LLM_BASE_URL;
}

export default {
  probeModelHealth,
  invalidateHealthCache,
  buildProbeUrl,
  normalizeLlmBaseUrl,
  DEFAULT_LOCAL_LLM_BASE_URL,
  HEALTH_CACHE_TTL_MS,
  PROBE_TIMEOUT_MS,
};
