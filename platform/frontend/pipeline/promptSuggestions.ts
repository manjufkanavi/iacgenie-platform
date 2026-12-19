// SPDX-License-Identifier: MPL-2.0
/**
 * Shared vocabulary + static catalog for prompt suggestions.
 *
 * This module is the single source of truth for what a "prompt suggestion"
 * IS (types) and what the built-in starter prompts ARE (STATIC_PROMPT_SUGGESTIONS).
 * It is deliberately pure: no imports, no network, no React — just types,
 * data and one normalization helper so that later tasks (local matcher,
 * LLM fetch client, merge logic) can share the same vocabulary.
 */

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

/** Canonical form of a suggestion label for dedupe: lowercase, trimmed,
 *  internal whitespace runs collapsed to single spaces. */
export function normalizeSuggestionLabel(label: string): string {
  return label.trim().toLowerCase().replace(/\s+/g, ' ');
}

// ---------------------------------------------------------------------------
// Local matcher + merge helpers
// ---------------------------------------------------------------------------

/** Split a normalized query into match tokens: lowercase alphanumeric runs
 *  of at least 3 characters (shorter fragments are treated as noise). */
function tokenizeQuery(nq: string): string[] {
  return nq.split(/[^a-z0-9]+/).filter((t) => t.length >= 3);
}

/** True when `needle` occurs in `haystack` as a whole word.
 *  Regex-safety invariant: needles are either [a-z0-9]+ tokens by construction
 *  or frozen-catalog keywords/categories ([a-z0-9-], hyphen regex-literal);
 *  raw user text never lands inside the pattern. */
function containsAsWord(haystack: string, needle: string): boolean {
  return new RegExp('\\b' + needle + '\\b').test(haystack);
}

/** Score the static catalog against a free-text query and return the best
 *  matches as plain PromptSuggestion rows (source: 'local').
 *
 *  Scoring factors (additive ACROSS groups; exclusivity WITHIN (b) and (d)):
 *   (a) TOKEN OVERLAP: +1 for every query token (3+ chars, [a-z0-9]+) that
 *       appears as a whole word in the normalized label + template text.
 *   (b) KEYWORD AFFINITY, exclusive per keyword:
 *         (b1) exact token equality (query tokens includes the normalized
 *              keyword) => +3; ELSE IF
 *         (b2) keyword appears as a whole word in the query => +2.
 *   (c) CATEGORY AFFINITY: +2 when the entry's category appears as a whole
 *       word in the query ('networking' does NOT match 'network';
 *       'config-mgmt' requires the literal hyphenated word).
 *   (d) PREFIX/EXACT BOOSTS — exclusive else-if cascade:
 *         query === normalized label => +10; ELSE IF label startsWith query
 *         => +6; ELSE IF query startsWith normalized label => +4.
 *
 *  Entries scoring 0 are excluded entirely, so irrelevant queries yield [].
 *  Ordering: score descending; ties broken deterministically by original
 *  catalog index ascending. Limit: clamp(input.limit ?? 5, min 1, max
 *  catalog length). A trimmed query shorter than 2 characters yields [].
 *
 *  Output shape: NEW objects { label, template, category, source: 'local' }
 *  built from the ORIGINAL (non-normalized) strings; id/keywords/featured
 *  are stripped. Pure and deterministic: no Date, no Math.random, no I/O,
 *  and no mutation of inputs or of the frozen catalog. */
export function matchSuggestions(input: SuggestionMatcherInput): SuggestionMatcherOutput {
  const nq = normalizeSuggestionLabel(input.query);
  if (nq.length < 2) return []; // empty/whitespace/<2 chars => []

  const tokens = tokenizeQuery(nq);
  const limit = Math.max(1, Math.min(input.limit ?? 5, STATIC_PROMPT_SUGGESTIONS.length));

  interface ScoredEntry {
    entry: StaticPromptSuggestion;
    index: number;
    score: number;
  }
  const scored: ScoredEntry[] = [];

  for (let i = 0; i < STATIC_PROMPT_SUGGESTIONS.length; i += 1) {
    const entry = STATIC_PROMPT_SUGGESTIONS[i];
    const normLabel = normalizeSuggestionLabel(entry.label);
    const text = normLabel + ' ' + normalizeSuggestionLabel(entry.template);
    let score = 0;

    // (a) TOKEN OVERLAP: +1 per token found as a whole word in label + template.
    for (const t of tokens) {
      if (containsAsWord(text, t)) score += 1;
    }

    // (b) KEYWORD AFFINITY, exclusive per keyword: exact token +3, else in-query +2.
    for (const kw of entry.keywords) {
      const nkw = normalizeSuggestionLabel(kw);
      if (tokens.includes(nkw)) {
        score += 3;
      } else if (containsAsWord(nq, nkw)) {
        score += 2;
      }
    }

    // (c) CATEGORY AFFINITY: whole-word category match in the query => +2.
    if (containsAsWord(nq, entry.category)) {
      score += 2;
    }

    // (d) PREFIX/EXACT BOOSTS — exclusive else-if cascade (+10 / +6 / +4).
    if (nq === normLabel) {
      score += 10;
    } else if (normLabel.startsWith(nq)) {
      score += 6;
    } else if (nq.startsWith(normLabel)) {
      score += 4;
    }

    // Zero-score entries are excluded, so irrelevant queries yield [].
    if (score > 0) {
      scored.push({ entry, index: i, score });
    }
  }

  // Score desc, ties broken deterministically by original catalog index asc.
  scored.sort((x, y) => (y.score - x.score) || (x.index - y.index));

  return scored.slice(0, limit).map(({ entry }) => ({
    label: entry.label,
    template: entry.template,
    category: entry.category,
    source: 'local' as const,
  }));
}

/** Coerce unknown input to a readonly suggestion array (Array.isArray check);
 *  null/undefined/non-array values become an empty array. */
function asRows(v: unknown): readonly PromptSuggestion[] {
  return Array.isArray(v) ? (v as readonly PromptSuggestion[]) : [];
}

/** Merge LLM-backed suggestions over local catalog matches.
 *
 *  Purpose: produce the final suggestion list shown to the user — typically
 *  mergeSuggestions(rows from POST /api/prompt-suggestions,
 *  matchSuggestions(query) output).
 *
 *  Rules:
 *   - LLM rows come FIRST (in input order), then catalog rows.
 *   - Rows that are not non-null objects, or that lack string label/template,
 *     are skipped.
 *   - Dedupe by normalizeSuggestionLabel(label); FIRST OCCURRENCE WINS.
 *   - Capped at 5 rows total.
 *   - null/undefined/non-array arguments are treated as empty arrays.
 *   - Inputs are never mutated; surviving rows pass through BY REFERENCE
 *     (no copying, no source stamping). Pure and deterministic. */
export function mergeSuggestions(
  llmSuggestions: readonly PromptSuggestion[] | null | undefined,
  catalogMatches: readonly PromptSuggestion[] | null | undefined
): PromptSuggestion[] {
  const llmRows = asRows(llmSuggestions);
  const catalogRows = asRows(catalogMatches);

  const seen = new Set<string>();
  const out: PromptSuggestion[] = [];
  for (const row of [...llmRows, ...catalogRows]) {
    if (typeof row !== 'object' || row === null) continue;
    const candidate = row as Partial<PromptSuggestion>;
    if (typeof candidate.label !== 'string' || typeof candidate.template !== 'string') continue;
    const key = normalizeSuggestionLabel(candidate.label);
    if (seen.has(key)) continue; // first occurrence wins
    seen.add(key);
    out.push(row);
    if (out.length >= 5) break;
  }
  return out;
}
