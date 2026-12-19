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
