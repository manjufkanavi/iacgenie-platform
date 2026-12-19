// SPDX-License-Identifier: MPL-2.0
/**
 * Prompt suggestions — shared vocabulary, static catalog, local matcher,
 * LLM fetch client and merge logic (kanban T2).
 *
 * This module is the single source of truth for what a "prompt suggestion"
 * IS (types), what the built-in starter prompts ARE (STATIC_PROMPT_SUGGESTIONS),
 * and how suggestions flow from the backend `POST /api/prompt-suggestions`
 * route into the UI: `matchSuggestions` answers instantly from the frozen
 * catalog, `fetchPromptSuggestions` asks the LLM-backed endpoint (never
 * throws; cached, abortable, deduped), and `mergeSuggestions` interleaves
 * both sources with cross-source dedupe. Conventions mirror
 * services/llmHealth.ts (cache/inFlight Maps, invalidate*Cache export,
 * timeout controllers).
 */

import { API_BASE } from '../apiBase';
import { getAuthHeaders } from '../services/authHeaders';

export type SuggestionCategory =
  | 'network'
  | 'compute'
  | 'storage'
  | 'database'
  | 'security'
  | 'observability'
  | 'config-mgmt'
  | 'mixed';

export type SuggestionSource = 'local' | 'llm';

export interface PromptSuggestion {
  label: string;
  template: string;
  category: SuggestionCategory;
  /** Origin of the row; omitted on static-catalog literals (they are inherently local). */
  source?: SuggestionSource;
}

/** Catalog entry: a PromptSuggestion plus stable identity + matching metadata. */
export interface StaticPromptSuggestion extends PromptSuggestion {
  id: string;          // stable kebab-case, derived from label
  keywords: string[];  // lowercase match tokens
  featured?: boolean;  // starter-chip subset
}

/** Input for the (future) local matcher. */
export interface SuggestionMatcherInput {
  query: string;
  limit?: number;      // default 5 at call sites
}

/** Output of the (future) local matcher. */
export type SuggestionMatcherOutput = PromptSuggestion[];

/** Options for the (future) LLM fetch client. */
export interface PromptSuggestionFetchOptions {
  projectId?: string;
  modelConfigId?: string;
  signal?: AbortSignal;
  /** Cloud-provider UX hint (aws|gcp|azure) — mirrors backend PromptSuggestionRequest.provider. */
  provider?: string;
  /** Configuration-management UX hint (none|ansible|chef|puppet) — mirrors backend cm_tool. */
  cmTool?: string;
  /** Output-type UX hint (opentofu|docker|kubernetes) — mirrors backend output_type. */
  outputType?: string;
}

/** Success payload of the (future) fetch client. The client itself returns
 *  `Promise<PromptSuggestionFetchResult | null>` — null = transport/contract failure. */
export interface PromptSuggestionFetchResult {
  suggestions: PromptSuggestion[];
  degraded: string | null;  // e.g. 'malformed_json' | 'no_model_config' | 'model_error' | 'timeout'
}

export const STATIC_PROMPT_SUGGESTIONS: readonly StaticPromptSuggestion[] =
  Object.freeze([
    {
      id: 'vpc-with-public-private-subnets',
      category: 'network',
      label: 'VPC with public/private subnets',
      template:
        'Deploy a VPC with public and private subnets across two AZs with NAT gateway',
      keywords: ['vpc', 'subnet', 'network', 'nat'],
      featured: true,
    },
    {
      id: 'vpc-nat-gateways',
      category: 'network',
      label: 'VPC + NAT gateways',
      template: 'VPC with isolated subnets and NAT gateways per AZ',
      keywords: ['vpc', 'nat', 'gateway', 'network'],
    },
    {
      id: 'alb-with-target-group',
      category: 'network',
      label: 'ALB with target group',
      template: 'Application load balancer with HTTPS listener and target group',
      keywords: ['alb', 'load-balancer', 'https', 'target-group'],
    },
    {
      id: 'eip-nat-for-private-hosts',
      category: 'network',
      label: 'EIP + NAT for private hosts',
      template: 'Static EIP attached to a NAT gateway for private subnet egress',
      keywords: ['eip', 'elastic-ip', 'nat', 'private-subnet', 'egress'],
    },
    {
      id: 'eks-cluster-with-redis',
      category: 'compute',
      label: 'EKS cluster with Redis',
      template:
        'EKS cluster with Redis and install OpenLiteSpeed with Helm and cert-manager in us-west-2',
      keywords: ['eks', 'kubernetes', 'redis', 'helm', 'cert-manager', 'openlitespeed'],
      featured: true,
    },
    {
      id: 'eks-fargate-profiles',
      category: 'compute',
      label: 'EKS + Fargate profiles',
      template: 'EKS cluster with Fargate profile for namespace isolation',
      keywords: ['eks', 'kubernetes', 'fargate', 'namespace'],
    },
    {
      id: 'ec2-auto-scaling-group',
      category: 'compute',
      label: 'EC2 auto-scaling group',
      template: 'EC2 auto-scaling group behind an ALB with launch template',
      keywords: ['ec2', 'autoscaling', 'asg', 'alb', 'launch-template'],
    },
    {
      id: 'lambda-api-gateway',
      category: 'compute',
      label: 'Lambda + API Gateway',
      template: 'Lambda function behind API Gateway with DynamoDB trigger',
      keywords: ['lambda', 'serverless', 'api-gateway', 'dynamodb'],
    },
    {
      id: 's3-static-site-with-cloudfront',
      category: 'storage',
      label: 'S3 static site with CloudFront',
      template: 'S3 static website with CloudFront and Origin Access Control',
      keywords: ['s3', 'static-site', 'cloudfront', 'oac', 'hosting'],
      featured: true,
    },
    {
      id: 's3-versioned-bucket-lifecycle',
      category: 'storage',
      label: 'S3 versioned bucket + lifecycle',
      template: 'Versioned S3 bucket with lifecycle rules to Glacier',
      keywords: ['s3', 'versioning', 'lifecycle', 'glacier', 'bucket'],
    },
    {
      id: 'rds-postgresql',
      category: 'storage',
      label: 'RDS PostgreSQL',
      template: 'RDS PostgreSQL instance with read replica and performance insights',
      keywords: ['rds', 'postgresql', 'postgres', 'read-replica'],
    },
    {
      id: 'efs-shared-volume',
      category: 'storage',
      label: 'EFS shared volume',
      template: 'EFS file system mounted across a compute fleet',
      keywords: ['efs', 'file-system', 'nfs', 'shared-storage'],
    },
    {
      id: 'dynamodb-table-gsi',
      category: 'database',
      label: 'DynamoDB table + GSI',
      template: 'DynamoDB table with pay-per-request billing and a GSI',
      keywords: ['dynamodb', 'gsi', 'nosql', 'table'],
    },
    {
      id: 'elasticache-redis-cluster',
      category: 'database',
      label: 'ElastiCache Redis cluster',
      template: 'ElastiCache Redis cluster with failover',
      keywords: ['elasticache', 'redis', 'cache', 'failover'],
    },
    {
      id: 'iam-role-instance-profile',
      category: 'security',
      label: 'IAM role + instance profile',
      template: 'Least-privilege IAM role and instance profile for web servers',
      keywords: ['iam', 'role', 'instance-profile', 'least-privilege'],
    },
    {
      id: 'kms-encryption-everywhere',
      category: 'security',
      label: 'KMS encryption everywhere',
      template: 'KMS customer-managed key encrypting S3, EBS and RDS',
      keywords: ['kms', 'encryption', 'customer-managed-key', 's3', 'ebs', 'rds'],
    },
    {
      id: 'waf-on-cloudfront',
      category: 'security',
      label: 'WAF on CloudFront',
      template: 'AWS WAF web ACL with rate limiting attached to CloudFront',
      keywords: ['waf', 'cloudfront', 'acl', 'rate-limiting'],
    },
    {
      id: 'cloudwatch-dashboards-alarms',
      category: 'observability',
      label: 'CloudWatch dashboards + alarms',
      template: 'CloudWatch dashboard and alarm set for CPU, 5xx and latency',
      keywords: ['cloudwatch', 'dashboard', 'alarm', 'monitoring', 'metrics'],
    },
    {
      id: 'ansible-managed-web-tier',
      category: 'config-mgmt',
      label: 'Ansible-managed web tier',
      template: 'Ansible playbook configuring Nginx on the web tier',
      keywords: ['ansible', 'nginx', 'configuration-management', 'web-tier'],
    },
    {
      id: 'three-tier-web-app',
      category: 'mixed',
      label: '3-tier web app',
      template:
        'Three-tier architecture: ALB, ECS service, RDS MySQL, ElastiCache Redis',
      keywords: ['three-tier', 'architecture', 'alb', 'ecs', 'rds', 'mysql', 'redis'],
    },
  ]);

/** Canonical form of a suggestion label, shared by query tokenization,
 *  cache keys and dedupe keys: lowercase, punctuation and whitespace runs
 *  collapsed to single spaces, trimmed. `'EKS  Cluster!'` → `'eks cluster'`. */
export function normalizeSuggestionLabel(label: string): string {
  return label
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, ' ')
    .trim();
}

/** Backend route (platform/backend/routers/prompt_suggestions.py). */
export const PROMPT_SUGGESTIONS_PATH = '/api/prompt-suggestions';

/** Hard ceiling on one suggestion request — strictly above the server's 20s litellm timeout. */
export const SUGGESTION_TIMEOUT_MS = 22_000;

/** Cached-suggestion lifetime (ms). */
export const SUGGESTION_CACHE_TTL_MS = 300_000;

/** LRU cap on cached prompts. */
const SUGGESTION_CACHE_MAX_ENTRIES = 20;

/** Mirrors the backend Pydantic `max_length` — longer prompts are truncated defensively. */
const MAX_PROMPT_LENGTH = 500;

/** Frontend mirror of the backend SUGGESTION_CATEGORIES tuple (services/prompt_suggestions.py). */
export const SUGGESTION_CATEGORIES: readonly SuggestionCategory[] = [
  'network',
  'compute',
  'storage',
  'database',
  'security',
  'observability',
  'config-mgmt',
  'mixed',
];

interface SuggestionCacheEntry {
  expiresAt: number;
  result: PromptSuggestionFetchResult;
}

const suggestionCache = new Map<string, SuggestionCacheEntry>();
const suggestionInFlight = new Map<string, Promise<PromptSuggestionFetchResult | null>>();

/** Clears the module-level cache + in-flight map (test isolation; mirrors invalidateHealthCache). */
export function invalidatePromptSuggestionsCache(): void {
  suggestionCache.clear();
  suggestionInFlight.clear();
}

/** Local autocomplete over the frozen catalog — pure, synchronous, no timers.
 *
 *  Scoring: +3 per query token that is a substring of any raw keyword OR of
 *  any normalized label token; +2 when the multi-token query is itself a
 *  substring of the normalized label. Ties break by catalog order (explicit
 *  two-key sort). Empty — or punctuation-only — queries match nothing; the
 *  starter chips take over.
 */
export function matchSuggestions(query: string, limit = 5): SuggestionMatcherOutput {
  const normalizedQuery = normalizeSuggestionLabel(query);
  const tokens = normalizedQuery.split(' ').filter(Boolean);
  if (tokens.length === 0) return [];

  const scored = STATIC_PROMPT_SUGGESTIONS.map((entry, index) => {
    const labelTokens = normalizeSuggestionLabel(entry.label).split(' ').filter(Boolean);
    let score = 0;
    for (const token of tokens) {
      const keywordHit = entry.keywords.some((keyword) => keyword.includes(token));
      const labelHit = labelTokens.some((labelToken) => labelToken.includes(token));
      if (keywordHit || labelHit) score += 3;
    }
    if (
      tokens.length > 1 &&
      normalizeSuggestionLabel(entry.label).includes(normalizedQuery)
    ) {
      score += 2;
    }
    return { entry, index, score };
  });

  return scored
    .filter((candidate) => candidate.score > 0)
    .sort((a, b) => b.score - a.score || a.index - b.index)
    .slice(0, Math.max(0, limit))
    .map((candidate) => candidate.entry);
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

/** Item-wise drop doctrine, mirroring the backend's per-item validation. */
function isWellFormedSuggestion(item: unknown): item is PromptSuggestion {
  if (!isPlainObject(item)) return false;
  const { label, template, category } = item;
  if (typeof label !== 'string' || !label.trim()) return false;
  if (typeof template !== 'string' || !template.trim()) return false;
  return SUGGESTION_CATEGORIES.includes(category as SuggestionCategory);
}

/** One POST against the backend route. NEVER throws — every failure mode
 *  collapses to `null` ("no opinion") so callers degrade silently. */
async function runSuggestionRequest(
  prompt: string,
  authHeaders: Record<string, string>,
  opts: PromptSuggestionFetchOptions
): Promise<PromptSuggestionFetchResult | null> {
  if (opts.signal?.aborted) return null;

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), SUGGESTION_TIMEOUT_MS);
  const forwardAbort = (): void => controller.abort();
  opts.signal?.addEventListener('abort', forwardAbort, { once: true });

  try {
    const response = await fetch(`${API_BASE}${PROMPT_SUGGESTIONS_PATH}`, {
      method: 'POST',
      headers: { Accept: 'application/json', ...authHeaders },
      body: JSON.stringify({
        prompt: prompt.slice(0, MAX_PROMPT_LENGTH),
        project_id: opts.projectId,
        model_config_id: opts.modelConfigId,
        provider: opts.provider,
        cm_tool: opts.cmTool,
        output_type: opts.outputType,
      }),
      signal: controller.signal,
    });

    // 401/422/5xx — the backend refuses or explodes; nothing to offer.
    if (!response?.ok) return null;

    let payload: unknown;
    try {
      payload = await response.json();
    } catch {
      // HTML error page / non-JSON body.
      return null;
    }
    if (!isPlainObject(payload)) return null;
    // A body WITHOUT a suggestions array is not our contract (this is what
    // generic `{}` fetch stubs return) — "no opinion", never an invented answer.
    if (!Array.isArray(payload.suggestions)) return null;

    const suggestions = payload.suggestions.filter(isWellFormedSuggestion);
    const degraded = typeof payload.degraded === 'string' ? payload.degraded : null;
    return { suggestions, degraded };
  } catch {
    // Offline, aborted, timed out — anything. Autocomplete degrades quietly.
    return null;
  } finally {
    clearTimeout(timer);
    opts.signal?.removeEventListener('abort', forwardAbort);
  }
}

/** LLM-backed suggestions for a prompt prefix. NEVER throws.
 *
 *  Contract: `null` = transport/contract failure (signed out, empty prompt,
 *  offline, timeout, unexpected body). Null is NOT cached — one blip must not
 *  kill autocomplete for the whole TTL. Successful results are cached for
 *  SUGGESTION_CACHE_TTL_MS under the normalized query PLUS the normalized
 *  (provider|cm_tool|output_type) preference tuple (project/model-config still
 *  intentionally share the entry — suggestions are persona-driven and
 *  model-agnostic; differing prefs get separate entries), capped at
 *  SUGGESTION_CACHE_MAX_ENTRIES entries (LRU), and one in-flight request is
 *  shared between concurrent identical callers.
 *  Documented consequence of the shared in-flight promise: one sharer's abort
 *  cancels the request for all sharers ("abort either way").
 */
export async function fetchPromptSuggestions(
  prompt: string,
  opts: PromptSuggestionFetchOptions = {}
): Promise<PromptSuggestionFetchResult | null> {
  const trimmed = prompt.trim();
  if (!trimmed) return null;

  // Auth FIRST: an anonymous browser must not consult the cache or the network.
  let authHeaders: Record<string, string>;
  try {
    authHeaders = getAuthHeaders();
  } catch {
    return null;
  }

  const prefPart = (value?: string): string => (value ? normalizeSuggestionLabel(value) : '');
  const key = `${normalizeSuggestionLabel(trimmed)}|${prefPart(opts.provider)}|${prefPart(opts.cmTool)}|${prefPart(opts.outputType)}`;
  const cached = suggestionCache.get(key);
  if (cached) {
    if (cached.expiresAt > Date.now()) {
      // LRU refresh: move to the most-recent end of insertion order.
      suggestionCache.delete(key);
      suggestionCache.set(key, cached);
      return cached.result;
    }
    suggestionCache.delete(key);
  }

  const alreadyInFlight = suggestionInFlight.get(key);
  if (alreadyInFlight) return alreadyInFlight;

  const request = runSuggestionRequest(trimmed, authHeaders, opts)
    .then((result) => {
      if (result) {
        suggestionCache.set(key, {
          expiresAt: Date.now() + SUGGESTION_CACHE_TTL_MS,
          result,
        });
        while (suggestionCache.size > SUGGESTION_CACHE_MAX_ENTRIES) {
          const oldest = suggestionCache.keys().next();
          if (oldest.done) break;
          suggestionCache.delete(oldest.value);
        }
      }
      return result;
    })
    .finally(() => {
      suggestionInFlight.delete(key);
    });

  suggestionInFlight.set(key, request);
  return request;
}

/** Interleave LLM and local rows: LLM first (input order preserved), local
 *  fills the remaining slots, cross-source dedupe on normalized label with
 *  first occurrence winning, hard cap at `limit`. Rows are returned by
 *  reference; `limit <= 0` yields `[]`. No `source` stamping (downstream
 *  styling is source-agnostic). */
export function mergeSuggestions(
  llm: PromptSuggestion[],
  local: PromptSuggestion[],
  limit = 5
): PromptSuggestion[] {
  if (limit <= 0) return [];
  const seen = new Set<string>();
  const merged: PromptSuggestion[] = [];
  for (const row of [...llm, ...local]) {
    const key = normalizeSuggestionLabel(row.label);
    if (!key || seen.has(key)) continue;
    seen.add(key);
    merged.push(row);
    if (merged.length >= limit) break;
  }
  return merged;
}
