// SPDX-License-Identifier: MPL-2.0
/**
 * LLM reachability probe — EVOLUTION-PLAN §5 U1.2.
 *
 * WHO DO WE ASK — THE BACKEND FIRST, THEN OURSELVES
 *   A browser fetching `<baseUrl>/models` can only succeed when the browser
 *   SHARES A NETWORK with the inference server. Splash / Ollama / LM Studio
 *   bind loopback on the workstation, so any dashboard served from somewhere
 *   else (a VM, a container stack, a colleague's tab) collected "connection
 *   refused" for a provider that was perfectly healthy — a fault blamed on the
 *   user's credentials. The BACKEND, by contrast, already knows how to reach
 *   those boxes (utils/gateway_host.py rewrites loopback onto Docker's host
 *   gateway and restores the `Host` header the daemon vets), so the authoritative
 *   probe is `GET /api/llm-health?base_url=...` on our OWN origin — the one
 *   place the browser is guaranteed to have a route.
 *
 *   The direct `<baseUrl>/models` fetch is KEPT as a fallback for backends old
 *   enough not to serve that route (404/HTML/absent JSON): a degraded answer is
 *   still better than no answer, and a same-machine developer loses nothing.
 *
 * WHY `/models` IS STILL THE QUESTION BEING ANSWERED
 *   It is the least invasive READ-ONLY surface that talks to the configured
 *   provider, and exactly what ModelConfigPanel already calls to auto-detect
 *   local models. Everything else under /api mutates state or demands a project
 *   id, so both legs probe the model listing and translate transport pain into
 *   human copy.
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

import { API_BASE } from '../apiBase';
import { getAuthHeaders } from './authHeaders';

/** Documented default when the user has not configured a provider yet. */
export const DEFAULT_LOCAL_LLM_BASE_URL = 'http://127.0.0.1:8000/v1';

/** Backend-side probe relay (platform/backend/routers/llm_health.py). */
export const HEALTH_RELAY_PATH = '/api/llm-health';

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

/** Single sentence for "no HTTP answer came back" — shared by both legs. */
function unreachableCopy(url: string): string {
  return `Cannot reach ${url} — connection refused or blocked (start the local model server, or pick another model)`;
}

/** Turns a raw transport exception into copy a human can act on. */
function describeTransportFailure(error: unknown, url: string): string {
  const name = error instanceof Error ? error.name : '';
  if (name === 'AbortError' || name === 'TimeoutError') {
    return `Timed out after ${PROBE_TIMEOUT_MS / 1000}s waiting for ${url}`;
  }
  return unreachableCopy(url);
}

/** Sentence for a verdict that arrived without authored copy (either leg). */
function summarizeVerdict(input: {
  ok: boolean;
  url: string;
  latencyMs: number;
  statusCode: number | null;
  model?: string;
}): string {
  const { ok, url, latencyMs, statusCode, model } = input;
  if (!ok && statusCode !== null && statusCode >= 500) {
    return `${url} answered HTTP ${statusCode} — the provider is up but unhealthy`;
  }
  if (!ok) {
    return unreachableCopy(url);
  }
  const suffix = statusCode === null ? '' : ` (HTTP ${statusCode})`;
  const modelNote = model ? ` · model ${model}` : '';
  return `Reached ${url} in ${latencyMs}ms${suffix}${modelNote}`;
}

/** Shape of `GET /api/llm-health` (every field is untrusted until proven). */
interface RelayVerdict {
  reachable?: unknown;
  status_code?: unknown;
  latency_ms?: unknown;
  detail?: unknown;
  url?: unknown;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

/**
 * Credentials for the relay, or `null` when there is nothing to send.
 *
 * Uses the house auth accessor (services/authHeaders.ts - the one every other
 * service in this folder calls). It THROWS when nobody is signed in, and an
 * anonymous browser has no business borrowing the server's network position,
 * so we stay on the direct leg instead of firing a doomed authorized request.
 *
 * Deliberately SYNCHRONOUS: it runs before the first `await` of the probe, so
 * an unsigned-in caller still issues its direct fetch in the same tick.
 */
function relayAuthHeaders(): Record<string, string> | null {
  try {
    return getAuthHeaders();
  } catch {
    return null;
  }
}

/**
 * Asks the BACKEND to probe the provider and translates its verdict.
 *
 * Returns `null` — "I have no opinion" — whenever the relay cannot answer: the
 * route is missing (older backend), the reply is not our JSON contract, or the
 * request blew up. `null` is NOT a failure: the caller drops back to the direct
 * browser probe, which is exactly what shipped before this existed.
 */
async function probeViaBackendRelay(
  baseUrl: string,
  directUrl: string,
  authHeaders: Record<string, string>,
  model?: string
): Promise<ModelHealthResult | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS);
  const startedAt = now();

  try {
    const relayUrl = `${API_BASE}${HEALTH_RELAY_PATH}?base_url=${encodeURIComponent(
      normalizeLlmBaseUrl(baseUrl)
    )}`;
    const response = await fetch(relayUrl, {
      method: 'GET',
      headers: { Accept: 'application/json', ...authHeaders },
      signal: controller.signal,
    });

    // 404/405 from a backend predating the route, or an HTML error page from a
    // proxy: neither can answer the question, so the direct leg decides.
    if (!response?.ok) return null;

    let payload: unknown;
    try {
      payload = await response.json();
    } catch {
      return null;
    }
    if (!isPlainObject(payload)) return null;

    const verdict = payload as RelayVerdict;
    // Narrowed through a LOCAL: `reachable` is the only field we trust blindly,
    // and anything else in the body is optional decoration.
    const reachable = verdict.reachable;
    if (typeof reachable !== 'boolean') return null;

    const reportedLatency =
      typeof verdict.latency_ms === 'number' && Number.isFinite(verdict.latency_ms)
        ? Math.max(0, Math.round(verdict.latency_ms))
        : elapsedSince(startedAt);
    const statusCode = typeof verdict.status_code === 'number' ? verdict.status_code : null;
    const probedUrl =
      typeof verdict.url === 'string' && verdict.url.trim() ? verdict.url : directUrl;
    const detail =
      typeof verdict.detail === 'string' && verdict.detail.trim()
        ? verdict.detail
        : summarizeVerdict({
            ok: reachable,
            url: probedUrl,
            latencyMs: reportedLatency,
            statusCode,
            model,
          });

    return {
      ok: reachable,
      latencyMs: reportedLatency,
      detail,
      statusCode,
      url: probedUrl,
    };
  } catch {
    // Aborted, offline, CORS-blocked: the relay is unavailable, not the provider.
    return null;
  } finally {
    clearTimeout(timer);
  }
}

/** Browser-direct probe — the ORIGINAL path, kept as the compatibility fallback. */
async function probeDirectly(url: string, model?: string): Promise<ModelHealthResult> {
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
    // A live server that answers 5xx is UP but BROKEN - never a green light.
    const ok = !(statusCode !== null && statusCode >= 500);

    return {
      ok,
      latencyMs,
      detail: summarizeVerdict({ ok, url, latencyMs, statusCode, model }),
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
 * One logical probe: trust the backend's vantage point first (it can reach a
 * host-run inference server the browser cannot), fall back to fetching the
 * provider ourselves when that relay cannot answer.
 */
async function runProbe(
  baseUrl: string,
  url: string,
  model?: string
): Promise<ModelHealthResult> {
  const authHeaders = relayAuthHeaders();
  if (authHeaders) {
    const relayed = await probeViaBackendRelay(baseUrl, url, authHeaders, model);
    if (relayed) return relayed;
  }
  return probeDirectly(url, model);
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

  const probe = runProbe(normalizeLlmBaseUrl(baseUrl), url, model || undefined)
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
  HEALTH_RELAY_PATH,
  DEFAULT_LOCAL_LLM_BASE_URL,
  HEALTH_CACHE_TTL_MS,
  PROBE_TIMEOUT_MS,
};
