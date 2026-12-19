// SPDX-License-Identifier: MPL-2.0
/**
 * Prompt suggestions — shared vocabulary, static catalog, local matcher,
 * LLM fetch client and merge logic (kanban T2).
 *
 * This module is the single source of truth for what a "prompt suggestion"
 * IS (types), what the built-in starter prompts ARE (STATIC_PROMPT_SUGGESTIONS),
 * and how suggestions flow from the backend `POST /api/prompt-suggestions`
 * route into the UI: `matchSuggestions` answers instantly from the frozen
 * multi-cloud catalog (AWS/GCP/Azure singles + senior-engineer combo stacks,
 * provider-filtered), `fetchPromptSuggestions` asks the LLM-backed endpoint (never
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

export type SuggestionSource = 'local' | 'llm' | 'instant';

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
  /** KEPT on the original 3 AWS entries (shape intact); no longer drives chips. */
  featured?: boolean;
  /** Cloud provider this entry belongs to; omitted = provider-agnostic (always matches). */
  provider?: 'aws' | 'gcp' | 'azure';
  /** Senior-engineer combo pattern (multi-service stack). */
  combos?: boolean;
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
      provider: 'aws',
    },
    {
      id: 'vpc-nat-gateways',
      category: 'network',
      label: 'VPC + NAT gateways',
      template: 'VPC with isolated subnets and NAT gateways per AZ',
      keywords: ['vpc', 'nat', 'gateway', 'network'],
      provider: 'aws',
    },
    {
      id: 'alb-with-target-group',
      category: 'network',
      label: 'ALB with target group',
      template: 'Application load balancer with HTTPS listener and target group',
      keywords: ['alb', 'load-balancer', 'https', 'target-group'],
      provider: 'aws',
    },
    {
      id: 'eip-nat-for-private-hosts',
      category: 'network',
      label: 'EIP + NAT for private hosts',
      template: 'Static EIP attached to a NAT gateway for private subnet egress',
      keywords: ['eip', 'elastic-ip', 'nat', 'private-subnet', 'egress'],
      provider: 'aws',
    },
    {
      id: 'eks-cluster-with-redis',
      category: 'compute',
      label: 'EKS cluster with Redis',
      template:
        'EKS cluster with Redis and install OpenLiteSpeed with Helm and cert-manager in us-west-2',
      keywords: ['eks', 'kubernetes', 'redis', 'helm', 'cert-manager', 'openlitespeed', 'k8s'],
      featured: true,
      provider: 'aws',
    },
    {
      id: 'eks-fargate-profiles',
      category: 'compute',
      label: 'EKS + Fargate profiles',
      template: 'EKS cluster with Fargate profile for namespace isolation',
      keywords: ['eks', 'kubernetes', 'fargate', 'namespace', 'k8s'],
      provider: 'aws',
    },
    {
      id: 'ec2-auto-scaling-group',
      category: 'compute',
      label: 'EC2 auto-scaling group',
      template: 'EC2 auto-scaling group behind an ALB with launch template',
      keywords: ['ec2', 'autoscaling', 'asg', 'alb', 'launch-template'],
      provider: 'aws',
    },
    {
      id: 'lambda-api-gateway',
      category: 'compute',
      label: 'Lambda + API Gateway',
      template: 'Lambda function behind API Gateway with DynamoDB trigger',
      keywords: ['lambda', 'serverless', 'api-gateway', 'dynamodb'],
      provider: 'aws',
    },
    {
      id: 's3-static-site-with-cloudfront',
      category: 'storage',
      label: 'S3 static site with CloudFront',
      template: 'S3 static website with CloudFront and Origin Access Control',
      keywords: ['s3', 'static-site', 'cloudfront', 'oac', 'hosting'],
      featured: true,
      provider: 'aws',
    },
    {
      id: 's3-versioned-bucket-lifecycle',
      category: 'storage',
      label: 'S3 versioned bucket + lifecycle',
      template: 'Versioned S3 bucket with lifecycle rules to Glacier',
      keywords: ['s3', 'versioning', 'lifecycle', 'glacier', 'bucket'],
      provider: 'aws',
    },
    {
      id: 'rds-postgresql',
      category: 'storage',
      label: 'RDS PostgreSQL',
      template: 'RDS PostgreSQL instance with read replica and performance insights',
      keywords: ['rds', 'postgresql', 'postgres', 'read-replica'],
      provider: 'aws',
    },
    {
      id: 'efs-shared-volume',
      category: 'storage',
      label: 'EFS shared volume',
      template: 'EFS file system mounted across a compute fleet',
      keywords: ['efs', 'file-system', 'nfs', 'shared-storage'],
      provider: 'aws',
    },
    {
      id: 'dynamodb-table-gsi',
      category: 'database',
      label: 'DynamoDB table + GSI',
      template: 'DynamoDB table with pay-per-request billing and a GSI',
      keywords: ['dynamodb', 'gsi', 'nosql', 'table'],
      provider: 'aws',
    },
    {
      id: 'elasticache-redis-cluster',
      category: 'database',
      label: 'ElastiCache Redis cluster',
      template: 'ElastiCache Redis cluster with failover',
      keywords: ['elasticache', 'redis', 'cache', 'failover'],
      provider: 'aws',
    },
    {
      id: 'iam-role-instance-profile',
      category: 'security',
      label: 'IAM role + instance profile',
      template: 'Least-privilege IAM role and instance profile for web servers',
      keywords: ['iam', 'role', 'instance-profile', 'least-privilege'],
      provider: 'aws',
    },
    {
      id: 'kms-encryption-everywhere',
      category: 'security',
      label: 'KMS encryption everywhere',
      template: 'KMS customer-managed key encrypting S3, EBS and RDS',
      keywords: ['kms', 'encryption', 'customer-managed-key', 's3', 'ebs', 'rds'],
      provider: 'aws',
    },
    {
      id: 'waf-on-cloudfront',
      category: 'security',
      label: 'WAF on CloudFront',
      template: 'AWS WAF web ACL with rate limiting attached to CloudFront',
      keywords: ['waf', 'cloudfront', 'acl', 'rate-limiting'],
      provider: 'aws',
    },
    {
      id: 'cloudwatch-dashboards-alarms',
      category: 'observability',
      label: 'CloudWatch dashboards + alarms',
      template: 'CloudWatch dashboard and alarm set for CPU, 5xx and latency',
      keywords: ['cloudwatch', 'dashboard', 'alarm', 'monitoring', 'metrics'],
      provider: 'aws',
    },
    {
      id: 'ansible-managed-web-tier',
      category: 'config-mgmt',
      label: 'Ansible-managed web tier',
      template: 'Ansible playbook configuring Nginx on the web tier',
      keywords: ['ansible', 'nginx', 'configuration-management', 'web-tier'],
      provider: 'aws',
    },
    {
      id: 'three-tier-web-app',
      category: 'mixed',
      label: '3-tier web app',
      template:
        'Three-tier architecture: ALB, ECS service, RDS MySQL, ElastiCache Redis',
      keywords: ['three-tier', 'architecture', 'alb', 'ecs', 'rds', 'mysql', 'redis'],
      provider: 'aws',
    },
    {
      id: 'gcp-compute-engine-instance',
      category: 'compute',
      label: 'Compute Engine instance',
      template:
        'Provision a Compute Engine instance with a custom machine type, startup script and IAP TCP tunnel access',
      keywords: ['compute-engine', 'gce', 'vm', 'instance', 'machine-type'],
      provider: 'gcp',
    },
    {
      id: 'gcp-gke-cluster',
      category: 'compute',
      label: 'GKE cluster',
      template:
        'Create a regional GKE cluster with dedicated node pools, Workload Identity and Artifact Registry integration',
      keywords: ['gke', 'kubernetes', 'google-kubernetes-engine', 'node-pool', 'workload-identity', 'k8s'],
      provider: 'gcp',
    },
    {
      id: 'gcp-cloud-run-service',
      category: 'compute',
      label: 'Cloud Run service',
      template:
        'Deploy a containerized service to Cloud Run with min-instances, concurrency tuning and Serverless VPC egress',
      keywords: ['cloud-run', 'serverless', 'container', 'revision', 'min-instances'],
      provider: 'gcp',
    },
    {
      id: 'gcp-cloud-storage-bucket',
      category: 'storage',
      label: 'Cloud Storage bucket',
      template:
        'Create a Cloud Storage bucket with uniform bucket-level access, lifecycle rules and customer-managed encryption',
      keywords: ['cloud-storage', 'gcs', 'bucket', 'object-storage', 'lifecycle'],
      provider: 'gcp',
    },
    {
      id: 'gcp-bigquery-dataset',
      category: 'database',
      label: 'BigQuery dataset',
      template:
        'Provision a BigQuery dataset with partitioned tables, row-level security and reserved slot capacity',
      keywords: ['bigquery', 'warehouse', 'analytics', 'partitioned-tables', 'reserved-slots'],
      provider: 'gcp',
    },
    {
      id: 'gcp-cloud-sql-postgresql',
      category: 'database',
      label: 'Cloud SQL PostgreSQL',
      template:
        'Stand up a Cloud SQL PostgreSQL instance with high availability, point-in-time recovery and a private IP connection',
      keywords: ['cloud-sql', 'postgresql', 'postgres', 'high-availability', 'private-ip'],
      provider: 'gcp',
    },
    {
      id: 'gcp-pubsub-topic',
      category: 'network',
      label: 'Pub/Sub topic',
      template:
        'Create a Pub/Sub topic with push subscriptions, a dead-letter topic and exactly-once delivery semantics',
      keywords: ['pubsub', 'topic', 'subscription', 'push-delivery', 'events'],
      provider: 'gcp',
    },
    {
      id: 'gcp-cloud-functions',
      category: 'compute',
      label: 'Cloud Functions',
      template:
        'Deploy a second-generation Cloud Function triggered by Pub/Sub behind a least-privilege service account',
      keywords: ['cloud-functions', 'serverless', 'event-driven', 'trigger', 'gen2'],
      provider: 'gcp',
    },
    {
      id: 'gcp-cloud-load-balancing',
      category: 'network',
      label: 'Cloud Load Balancing',
      template:
        'Configure a global external Application Load Balancer with Cloud CDN, SSL policy and health checks',
      keywords: ['load-balancing', 'forwarding-rule', 'https', 'ssl-policy', 'cloud-cdn'],
      provider: 'gcp',
    },
    {
      id: 'gcp-vpc-network',
      category: 'network',
      label: 'VPC network',
      template:
        'Create a VPC with regional subnets, custom firewall rules and Private Google Access enabled',
      keywords: ['vpc', 'network', 'subnet', 'private-google-access', 'firewall-rules'],
      provider: 'gcp',
    },
    {
      id: 'gcp-iam-custom-roles',
      category: 'security',
      label: 'IAM custom roles',
      template:
        'Define custom IAM roles and grant least-privilege bindings through groups rather than individual principals',
      keywords: ['iam', 'custom-role', 'bindings', 'least-privilege', 'permissions'],
      provider: 'gcp',
    },
    {
      id: 'gcp-cloud-armor-policy',
      category: 'security',
      label: 'Cloud Armor policy',
      template:
        'Attach a Cloud Armor policy with adaptive protection and rate limiting to an external load balancer',
      keywords: ['cloud-armor', 'waf', 'ddos', 'adaptive-protection', 'preconfigured-rules'],
      provider: 'gcp',
    },
    {
      id: 'gcp-cloud-logging-monitoring',
      category: 'observability',
      label: 'Cloud Logging and Monitoring',
      template:
        'Enable Cloud Logging routed through sinks and a Cloud Monitoring dashboard with SLO-based alerting policies',
      keywords: ['cloud-logging', 'monitoring', 'dashboard', 'slo', 'alerting-policy'],
      provider: 'gcp',
    },
    {
      id: 'gcp-secret-manager',
      category: 'security',
      label: 'Secret Manager secrets',
      template:
        'Store application secrets in Secret Manager with automatic rotation, IAM gating and audit logging',
      keywords: ['secret-manager', 'secrets', 'rotation', 'audit-logging', 'iam-gating'],
      provider: 'gcp',
    },
    {
      id: 'gcp-memorystore-redis',
      category: 'database',
      label: 'Memorystore for Redis',
      template:
        'Provision a Memorystore for Redis replica instance inside a VPC with in-transit encryption option',
      keywords: ['memorystore', 'redis', 'cache', 'replica', 'basic-tier'],
      provider: 'gcp',
    },
    {
      id: 'azure-virtual-machines',
      category: 'compute',
      label: 'Virtual Machines',
      template:
        'Create a Virtual Machine with managed disks, an availability zone placement and striped data disks',
      keywords: ['virtual-machines', 'vm', 'managed-disks', 'availability-zone', 'data-disk'],
      provider: 'azure',
    },
    {
      id: 'azure-aks-cluster',
      category: 'compute',
      label: 'AKS cluster',
      template:
        'Deploy an AKS cluster separating system and user node pools with Azure CNI and workload identity',
      keywords: ['aks', 'kubernetes', 'container', 'azure-cni', 'workload-identity', 'k8s'],
      provider: 'azure',
    },
    {
      id: 'azure-app-service-plan',
      category: 'compute',
      label: 'App Service plan',
      template:
        'Create a Linux App Service plan with deployment slots, autoscale rules and managed certificates',
      keywords: ['app-service', 'web-app', 'deployment-slots', 'autoscale', 'linux'],
      provider: 'azure',
    },
    {
      id: 'azure-blob-storage',
      category: 'storage',
      label: 'Blob Storage account',
      template:
        'Create a Storage Account with Blob containers, immutable versioning and private endpoints',
      keywords: ['blob', 'storage-account', 'containers', 'immutable-versioning', 'private-endpoint'],
      provider: 'azure',
    },
    {
      id: 'azure-sql-database',
      category: 'database',
      label: 'Azure SQL Database',
      template:
        'Provision Azure SQL Database on a serverless vCore tier with short-retain backups and auditing',
      keywords: ['azure-sql', 'sql-database', 'vcore', 'short-retain-backup', 'auditing'],
      provider: 'azure',
    },
    {
      id: 'azure-function-app',
      category: 'compute',
      label: 'Function Apps',
      template:
        'Host a Function App on a Consumption plan with managed identity and Application Insights tracing',
      keywords: ['function-app', 'serverless', 'consumption-plan', 'managed-identity', 'application-insights'],
      provider: 'azure',
    },
    {
      id: 'azure-api-management',
      category: 'network',
      label: 'API Management',
      template:
        'Publish APIs through API Management with product tiers, throttling policies and JWT validation',
      keywords: ['api-management', 'apim', 'gateway', 'throttling', 'jwt-validation'],
      provider: 'azure',
    },
    {
      id: 'azure-vnet',
      category: 'network',
      label: 'Virtual Network (VNet)',
      template:
        'Design a VNet with segregated subnets, NSG associations and hub-and-spoke peering',
      keywords: ['vnet', 'virtual-network', 'subnet', 'peering', 'address-space'],
      provider: 'azure',
    },
    {
      id: 'azure-nsg',
      category: 'security',
      label: 'Network Security Group',
      template:
        'Apply a Network Security Group with least-privilege rules and flow log enablement',
      keywords: ['nsg', 'network-security-group', 'rules', 'flow-logs', 'least-privilege'],
      provider: 'azure',
    },
    {
      id: 'azure-entra-id',
      category: 'security',
      label: 'Entra ID',
      template:
        'Configure Entra ID service principals, app registrations and periodic access reviews',
      keywords: ['entra', 'entra-id', 'service-principal', 'app-registration', 'access-reviews'],
      provider: 'azure',
    },
    {
      id: 'azure-key-vault',
      category: 'security',
      label: 'Key Vault',
      template:
        'Create a Key Vault with RBAC authorization, soft-delete and purge protection',
      keywords: ['key-vault', 'secrets', 'rbac', 'soft-delete', 'purge-protection'],
      provider: 'azure',
    },
    {
      id: 'azure-monitor',
      category: 'observability',
      label: 'Azure Monitor',
      template:
        'Enable Azure Monitor with metric alerts, autoscale settings and a shared workbook dashboard',
      keywords: ['azure-monitor', 'metrics', 'metric-alerts', 'workbook', 'autoscale-settings'],
      provider: 'azure',
    },
    {
      id: 'azure-log-analytics',
      category: 'observability',
      label: 'Log Analytics workspace',
      template:
        'Create a Log Analytics workspace with retention policies, alert rules and saved queries',
      keywords: ['log-analytics', 'logs', 'retention-policy', 'alert-rules', 'queries'],
      provider: 'azure',
    },
    {
      id: 'azure-container-registry',
      category: 'storage',
      label: 'Container Registry',
      template:
        'Create an Azure Container Registry with geo-replication, content trust and managed-identity pull',
      keywords: ['container-registry', 'acr', 'images', 'geo-replication', 'content-trust'],
      provider: 'azure',
    },
    {
      id: 'azure-front-door',
      category: 'network',
      label: 'Front Door',
      template:
        'Place Front Door in front of web apps with a WAF policy, health probes and custom domains',
      keywords: ['front-door', 'cdn', 'edge', 'waf-policy', 'health-probes', 'custom-domain'],
      provider: 'azure',
    },
    {
      id: 'combo-aws-ec2-nginx',
      category: 'config-mgmt',
      label: 'EC2 + Nginx web server',
      template:
        'EC2 instance running Nginx provisioned via configuration management (Ansible/Chef/Puppet as configured) with a security group allowing 80/443',
      keywords: ['ec2', 'nginx', 'web-server', 'security-group', 'configuration-management'],
      provider: 'aws',
      combos: true,
    },
    {
      id: 'combo-aws-ec2-cron-jobs',
      category: 'config-mgmt',
      label: 'EC2 + scheduled cron jobs',
      template:
        'EC2 fleet with logrotate and backup cron jobs applied by a configuration management role (Ansible/Chef/Puppet as configured)',
      keywords: ['ec2', 'cron', 'logrotate', 'backup', 'scheduled-jobs'],
      provider: 'aws',
      combos: true,
    },
    {
      id: 'combo-aws-ec2-cloudwatch-agent',
      category: 'observability',
      label: 'EC2 + CloudWatch agent',
      template:
        'EC2 instances streaming metrics and logs to CloudWatch through the unified CloudWatch agent',
      keywords: ['ec2', 'cloudwatch', 'agent', 'metrics', 'logs'],
      provider: 'aws',
      combos: true,
    },
    {
      id: 'combo-aws-eks-ingress-redis',
      category: 'compute',
      label: 'EKS + ingress + Redis',
      template:
        'EKS cluster with an ingress controller and ElastiCache Redis reachable from the application namespace',
      keywords: ['eks', 'ingress', 'redis', 'kubernetes', 'app-namespace', 'k8s'],
      provider: 'aws',
      combos: true,
    },
    {
      id: 'combo-aws-lambda-dynamodb-eventbridge',
      category: 'mixed',
      label: 'Lambda + DynamoDB + EventBridge',
      template:
        'Serverless pipeline with Lambda writing to DynamoDB while EventBridge rules fan events out to subscribers',
      keywords: ['lambda', 'dynamodb', 'eventbridge', 'serverless', 'fan-out'],
      provider: 'aws',
      combos: true,
    },
    {
      id: 'combo-aws-s3-cloudfront-hosting',
      category: 'storage',
      label: 'S3 + CloudFront hosting combo',
      template:
        'S3 bucket and CloudFront distribution serving a hosted website with Origin Access Control and HTTPS-only',
      keywords: ['s3', 'cloudfront', 'hosting', 'combo', 'https-only'],
      provider: 'aws',
      combos: true,
    },
    {
      id: 'combo-gcp-gce-nginx',
      category: 'config-mgmt',
      label: 'GCE + Nginx behind Cloud LB',
      template:
        'Compute Engine instances running Nginx via a Chef cookbook behind Cloud Load Balancing (Ansible/Puppet as configured)',
      keywords: ['gce', 'nginx', 'chef', 'cookbook', 'cloud-load-balancing'],
      provider: 'gcp',
      combos: true,
    },
    {
      id: 'combo-gcp-gce-cron-baseline',
      category: 'config-mgmt',
      label: 'GCE + cron baseline',
      template:
        'Compute Engine baseline with cron maintenance jobs applied by a Puppet class (Ansible/Chef as configured)',
      keywords: ['gce', 'cron', 'puppet', 'baseline', 'maintenance-jobs'],
      provider: 'gcp',
      combos: true,
    },
    {
      id: 'combo-gcp-cloud-run-sql-proxy',
      category: 'compute',
      label: 'Cloud Run + Cloud SQL Proxy',
      template:
        'Cloud Run service connecting to Cloud SQL through the Cloud SQL Auth Proxy over a Serverless VPC connector',
      keywords: ['cloud-run', 'cloud-sql', 'auth-proxy', 'connector', 'private-ip'],
      provider: 'gcp',
      combos: true,
    },
    {
      id: 'combo-azure-vm-nginx',
      category: 'config-mgmt',
      label: 'Azure VM + Nginx',
      template:
        'Azure Virtual Machine running Nginx provisioned via configuration management (Ansible playbook; Chef/Puppet as configured) with NSG rules for 80/443',
      keywords: ['vm', 'nginx', 'ansible', 'playbook', 'nsg'],
      provider: 'azure',
      combos: true,
    },
    {
      id: 'combo-azure-vm-cron-baseline',
      category: 'config-mgmt',
      label: 'Azure VM + cron baseline',
      template:
        'Azure Linux VM with a cron baseline (logrotate, tmpfiles, backup windows) applied via configuration management (Ansible/Chef/Puppet as configured)',
      keywords: ['vm', 'cron', 'baseline', 'logrotate', 'linux'],
      provider: 'azure',
      combos: true,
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

/** Backend route for the zero-LLM Tier-1 instant endpoint (card T5). */
export const PROMPT_SUGGESTIONS_INSTANT_PATH = '/api/prompt-suggestions/instant';

/** Hard ceiling on one INSTANT request (Q4). Zero-LLM endpoint — the 22s LLM
 *  ceiling would hang the typing lane, so a tight 5s abort wins. */
export const INSTANT_SUGGESTION_TIMEOUT_MS = 5_000;

const instantCache = new Map<string, SuggestionCacheEntry>();
const instantInFlight = new Map<string, Promise<PromptSuggestionFetchResult | null>>();

/** Clears the module-level caches + in-flight maps (test isolation; mirrors invalidateHealthCache). */
export function invalidatePromptSuggestionsCache(): void {
  suggestionCache.clear();
  suggestionInFlight.clear();
  instantCache.clear();
  instantInFlight.clear();
  shownTelemetryDedupe.clear();
}

/** Levenshtein edit distance (standard two-row DP; module-private). */
function levenshtein(a: string, b: string): number {
  const m = a.length;
  const n = b.length;
  if (m === 0) return n;
  if (n === 0) return m;
  let prev: number[] = Array.from({ length: n + 1 }, (_, j) => j);
  let curr: number[] = new Array<number>(n + 1);
  for (let i = 1; i <= m; i++) {
    curr[0] = i;
    for (let j = 1; j <= n; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      curr[j] = Math.min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost);
    }
    [prev, curr] = [curr, prev];
  }
  return prev[n];
}

function isAsciiAlnum(ch: string): boolean {
  return /[a-z0-9]/i.test(ch);
}

// --- Fuzzy scorer tuning constants (card T8, Step 4 tuning loop) ---
const MATCH_BASE = 1.0;        // per matched query char
const RUN_BONUS = 1.0;         // per consecutive matched char (idx === prevMatchPos + 1)
const BOUNDARY_BONUS = 0.5;    // matched char at word start (idx === 0 || prev char non-alphanumeric)
const FIRST_MATCH_BONUS = 1.0; // first query char matches at idx === 0
const GAP_PENALTY = 0.25;      // per skipped candidate char between successive matches
const TYPO_SIM_THRESHOLD = 0.65;   // admit query token at bestSim >= threshold
const TYPO_WEIGHT = 2.5;           // per admitted token: TYPO_WEIGHT * bestSim
const MIN_ADMIT_SCORE = 0.70;      // admission floor on normalized = raw * 10 / candidate.length
// T8 Step-4 tuning: starting value 0.30 admitted gappy Component-A walks for
// short noise queries (e.g. 'cron' picked up 'WAF on CloudFront' at 0.65 and
// 'S3 + CloudFront hosting combo' at 0.64). 0.70 rejects those while every
// legitimate perfect/subword match clears it comfortably (>= 0.94 observed);
// typo-rescue rows (typoRaw > 0) bypass the floor by design.
const MAX_TOKEN_LEN_FOR_TYPO = 24; // skip Component B for longer tokens

/** Fuzzy score of one query against one catalog entry. 0 = reject; otherwise
 *  the RAW rank score (ranking uses raw, per correction C1 — length
 *  normalization feeds the ADMISSION THRESHOLD only).
 *
 *  Component A — strict fzf-style subsequence walk (greedy first occurrence):
 *  every query char must appear in order; first-match/run/boundary bonuses,
 *  per-skipped-char gap penalty. Component B — typo rescue: per query token,
 *  best token-level Levenshtein similarity against candidate tokens (label +
 *  keywords; template EXCLUDED per Q2), admitted at sim >= TYPO_SIM_THRESHOLD. */
function fuzzyScore(normalizedQuery: string, entry: StaticPromptSuggestion): number {
  const candidate = normalizeSuggestionLabel(`${entry.label} ${entry.keywords.join(' ')}`);
  const qChars = normalizedQuery.replace(/ /g, '');
  if (!qChars) return 0;

  // Component A — strict subsequence walk (REQUIRED in order for A to count).
  let raw = 0;
  let pos = 0;
  let prevMatchPos = -2;
  let matched = 0;
  for (const ch of qChars) {
    const idx = candidate.indexOf(ch, pos);
    if (idx < 0) {
      raw = Number.NEGATIVE_INFINITY;
      break;
    }
    if (idx === 0) raw += FIRST_MATCH_BONUS;
    if (idx === prevMatchPos + 1) raw += RUN_BONUS;
    if (idx === 0 || !isAsciiAlnum(candidate[idx - 1])) raw += BOUNDARY_BONUS;
    raw += MATCH_BASE;
    raw -= GAP_PENALTY * Math.max(0, idx - prevMatchPos - 1);
    prevMatchPos = idx;
    pos = idx + 1;
    matched += 1;
  }
  const componentA = matched === qChars.length ? Math.max(0, raw) : 0;

  // Component B — typo rescue via per-token best similarity. Two Step-4
  // tuning rules (both preserve every pinned case):
  //  1. Comparison tokens are the RAW aliases (normalized label words +
  //     UNsplit keywords), not the flattened candidate string — 'cloud-run'
  //     is ONE alias, so its prefix 'cloud' must not read as an exact-token
  //     hit (otherwise every GCP 'cloud-*' entry outscores 'CloudWatch').
  //  2. An EXACT token match only adds score when Component A cannot admit
  //     on its own (componentA below the normalized floor). When A already
  //     clears the floor, exact-token duplication adds nothing to ranking
  //     and would distort cross-entry comparison (again: 'cloud' is an exact
  //     word of 'Cloud Run service' but not of 'CloudWatch …'). True typo
  //     hits (0 < sim < 1) always count — they are the rescue signal.
  const candidateTokens = [
    ...normalizeSuggestionLabel(entry.label).split(' ').filter(Boolean),
    ...entry.keywords,
  ];
  const componentANorm = (componentA * 10) / candidate.length;
  let typoRaw = 0;
  for (const token of normalizedQuery.split(' ').filter(Boolean)) {
    if (token.length > MAX_TOKEN_LEN_FOR_TYPO) continue;
    let bestSim = 0;
    let bestLev = Number.POSITIVE_INFINITY;
    for (const candidateToken of candidateTokens) {
      const lev = levenshtein(token, candidateToken);
      const sim = 1 - lev / Math.max(token.length, candidateToken.length);
      if (sim > bestSim) {
        bestSim = sim;
        bestLev = lev;
      }
    }
    if (bestSim >= TYPO_SIM_THRESHOLD) {
      const aSelfAdmits = componentA > 0 && componentANorm >= MIN_ADMIT_SCORE;
      const redundantExact = bestLev === 0 && aSelfAdmits;
      if (!redundantExact) typoRaw += TYPO_WEIGHT * bestSim;
    }
  }

  const total = componentA + typoRaw;
  if (total <= 0) return 0;
  // C1 doctrine: rank on RAW; length normalization gates ADMISSION only.
  const admitted = typoRaw > 0 || (total * 10) / candidate.length >= MIN_ADMIT_SCORE;
  return admitted ? total : 0;
}

/** Local autocomplete over the frozen catalog — pure, synchronous, no timers.
 *
 *  T8 scoring core: fzf-style strict subsequence walk (Component A: match/run/
 *  boundary bonuses, gap penalty) plus a token-level Levenshtein typo-rescue
 *  tier (Component B, sim >= 0.65) over label + keywords. Raw scores drive
 *  ranking; length-normalized scores gate admission (C1 doctrine). Ties break
 *  by catalog order (explicit two-key sort). Empty — or punctuation-only —
 *  queries match nothing; the starter chips take over. */
export function matchSuggestions(
  query: string,
  limit = 5,
  provider?: string
): SuggestionMatcherOutput {
  const normalizedQuery = normalizeSuggestionLabel(query);
  const tokens = normalizedQuery.split(' ').filter(Boolean);
  if (tokens.length === 0) return [];

  // Provider filter: entries WITHOUT a provider always match; entries WITH a
  // provider match only when equal to the normalized selection. Unset/empty
  // selection -> no filtering (pool === full catalog, index order preserved).
  // Unknown provider strings match nothing tagged (strict equality).
  const selected = provider ? normalizeSuggestionLabel(provider) : '';
  const pool = STATIC_PROMPT_SUGGESTIONS.filter((entry) =>
    !entry.provider || !selected || entry.provider === selected
  );

  const scored = pool.map((entry, index) => ({
    entry,
    index,
    score: fuzzyScore(normalizedQuery, entry),
  }));

  return scored
    .filter((candidate) => candidate.score > 0)
    .sort((a, b) => b.score - a.score || a.index - b.index)
    .slice(0, Math.max(0, limit))
    .map((candidate) => candidate.entry);
}

/** Starter chips for the empty textarea: first 3 non-combo entries of the
 *  selected provider in catalog order; falls back to the original featured
 *  starters when fewer than 3 qualify. Unset provider → unfiltered head
 *  (AWS-first by catalog order). */
export function getFeaturedStarters(provider?: string): string[] {
  const selected = provider ? normalizeSuggestionLabel(provider) : '';
  const pool = STATIC_PROMPT_SUGGESTIONS.filter((entry) => {
    if (entry.combos) return false;
    if (!entry.provider) return true;
    if (!selected) return true;
    return entry.provider === selected;
  });
  const chips = pool.slice(0, 3).map((entry) => entry.label);
  if (chips.length >= 3) return chips;
  return STATIC_PROMPT_SUGGESTIONS.filter((entry) => entry.featured)
    .slice(0, 3)
    .map((entry) => entry.label);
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

/** One POST against the instant Tier-1 route. NEVER throws — every failure
 *  mode collapses to `null` ("no opinion"), mirroring runSuggestionRequest. */
async function runInstantRequest(
  prompt: string,
  authHeaders: Record<string, string>,
  opts: PromptSuggestionFetchOptions
): Promise<PromptSuggestionFetchResult | null> {
  if (opts.signal?.aborted) return null;

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), INSTANT_SUGGESTION_TIMEOUT_MS);
  const forwardAbort = (): void => controller.abort();
  opts.signal?.addEventListener('abort', forwardAbort, { once: true });

  try {
    const response = await fetch(`${API_BASE}${PROMPT_SUGGESTIONS_INSTANT_PATH}`, {
      method: 'POST',
      headers: { Accept: 'application/json', ...authHeaders },
      body: JSON.stringify({
        prompt: prompt.slice(0, MAX_PROMPT_LENGTH),
        project_id: opts.projectId,
        provider: opts.provider,
        cm_tool: opts.cmTool,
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
    // Offline, aborted, timed out — anything. The typing lane degrades quietly.
    return null;
  } finally {
    clearTimeout(timer);
    opts.signal?.removeEventListener('abort', forwardAbort);
  }
}

/** Zero-LLM Tier-1 suggestions for a prompt prefix. NEVER throws.
 *
 *  Contract mirrors fetchPromptSuggestions: `null` = transport/contract
 *  failure (signed out, empty prompt, offline, timeout, unexpected body) and
 *  is NOT cached. Successful results (including degraded payloads such as
 *  `degraded='no_catalog'` — callers should treat that as empty) are cached
 *  for SUGGESTION_CACHE_TTL_MS under the normalized query PLUS the normalized
 *  (provider|cm_tool) tuple — output_type is DELIBERATELY excluded (the instant
 *  endpoint ignores it server-side, Q3), capped at SUGGESTION_CACHE_MAX_ENTRIES
 *  entries (LRU), with one in-flight request shared between concurrent
 *  identical callers. Same documented consequence: one sharer's abort cancels
 *  the request for all sharers ("abort either way").
 */
export async function fetchInstantSuggestions(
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
  const key = `${normalizeSuggestionLabel(trimmed)}|${prefPart(opts.provider)}|${prefPart(opts.cmTool)}`;
  const cached = instantCache.get(key);
  if (cached) {
    if (cached.expiresAt > Date.now()) {
      // LRU refresh: move to the most-recent end of insertion order.
      instantCache.delete(key);
      instantCache.set(key, cached);
      return cached.result;
    }
    instantCache.delete(key);
  }

  const alreadyInFlight = instantInFlight.get(key);
  if (alreadyInFlight) return alreadyInFlight;

  const request = runInstantRequest(trimmed, authHeaders, opts)
    .then((result) => {
      if (result) {
        instantCache.set(key, {
          expiresAt: Date.now() + SUGGESTION_CACHE_TTL_MS,
          result,
        });
        while (instantCache.size > SUGGESTION_CACHE_MAX_ENTRIES) {
          const oldest = instantCache.keys().next();
          if (oldest.done) break;
          instantCache.delete(oldest.value);
        }
      }
      return result;
    })
    .finally(() => {
      instantInFlight.delete(key);
    });

  instantInFlight.set(key, request);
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


// --- Suggestion telemetry (card T9) ---

/** Telemetry route (backend routers/suggestion_telemetry.py). */
export const SUGGESTION_TELEMETRY_PATH = '/api/suggestion-telemetry';

/** Impression tiers — mirror backend Literal["local","index","llm"]. */
export type SuggestionTelemetryTier = 'local' | 'index' | 'llm';

export interface SuggestionTelemetryPayload {
  event: 'shown' | 'accepted' | 'dismissed';
  tier: SuggestionTelemetryTier;
  category: string;
  provider: string;
  cm_tool: string;
  /** base36 hash of the NORMALIZED label — raw label text never leaves the client. */
  label_hash: string;
}

/** Stable short hash (djb2 → base36) of the normalized label. Deterministic;
 *  collision-tolerant is fine for analytics; guarantees no raw label leaks. */
export function hashSuggestionLabel(label: string): string {
  const normalized = normalizeSuggestionLabel(label);
  let h = 5381;
  for (let i = 0; i < normalized.length; i++) {
    h = ((h << 5) + h + normalized.charCodeAt(i)) | 0;
  }
  return Math.abs(h).toString(36);
}

/** 'shown' dedupe: (label_hash|tier) keys, cleared on dropdown close/reopen. */
const shownTelemetryDedupe = new Set<string>();

export function clearShownTelemetryDedupe(): void {
  shownTelemetryDedupe.clear();
}

/** Fire-and-forget telemetry POST. NEVER throws, NEVER blocks the UI; every failure
 *  is invisible. 'shown' events dedupe per (label_hash, tier) until the Set is cleared.
 *  Async so tests can await; call sites intentionally do NOT await (fire-and-forget). */
export async function sendSuggestionTelemetry(
  payload: SuggestionTelemetryPayload
): Promise<void> {
  if (payload.event === 'shown') {
    const key = `${payload.label_hash}|${payload.tier}`;
    if (shownTelemetryDedupe.has(key)) return;
    shownTelemetryDedupe.add(key);
  }
  try {
    const authHeaders = getAuthHeaders();
    await fetch(`${API_BASE}${SUGGESTION_TELEMETRY_PATH}`, {
      method: 'POST',
      headers: {
        ...authHeaders,
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify(payload),
    });
  } catch {
    // Telemetry failures are invisible by design (D4): signed out, offline, 4xx/5xx — all silent.
  }
}
