// SPDX-License-Identifier: MPL-2.0
/**
 * BUG 4 — services-first review view. Replaces the generic key/value
 * SpecSummary AND the composite-only CompositeSpecCards as the primary spec
 * display for BOTH flat-legacy and composite specs. Assumes the reviewer does
 * not read IaC: every resource becomes a friendly service card (icon + plain
 * name + one-line description), grouped into Provisioning ("services to be
 * created") vs Configuration lanes, with provider/region summary chips. Raw
 * JSON survives behind a Technical-details disclosure.
 *
 * Spec contract mirrored from backend services/spec_components.py +
 * agents/clarify_agent.py: top-level `resources` projects the opentofu
 * component; CM components carry `intent` + `targets`; pure-CM specs use
 * provider "existing-infrastructure" and no cloud resources.
 */
import React, { useMemo } from 'react';
import {
  Boxes, Cloud, Container, Database, FunctionSquare, Globe, HardDrive,
  KeyRound, Layers, Lock, MessagesSquare, Network, Package, Server,
  ShieldCheck, Table, Wrench, Zap,
} from 'lucide-react';
import { splitComponents, type ParsedSpec, type SpecComponent } from './compositeSpec';

/** Cap mirroring backend `spec_components._PLAN_RESOURCE_CAP` (per lane). */
const RESOURCE_CAP = 12;

interface ServiceMeta {
  /** Friendly, IaC-free name shown as the card title. */
  name: string;
  /** Plain-language one-liner for users who don't read HCL. */
  description: string;
  icon: React.ComponentType<{ size?: number | string; className?: string }>;
}

/** Ordered prefix rules — FIRST match wins (specific before generic). */
const SERVICE_CATALOG: Array<{ prefix: string; meta: ServiceMeta }> = [
  // --- AWS -----------------------------------------------------------------
  { prefix: 'aws_db_instance', meta: { name: 'Database', description: 'Managed relational database instance.', icon: Database } },
  { prefix: 'aws_db_cluster', meta: { name: 'Database cluster', description: 'Managed relational database cluster.', icon: Database } },
  { prefix: 'aws_rds_', meta: { name: 'Database', description: 'Managed relational database (RDS).', icon: Database } },
  { prefix: 'aws_dynamodb', meta: { name: 'NoSQL table', description: 'Serverless NoSQL key-value table.', icon: Table } },
  { prefix: 'aws_elasticache', meta: { name: 'Cache', description: 'In-memory cache (Redis/Memcached) for fast reads.', icon: Zap } },
  { prefix: 'aws_eks', meta: { name: 'Kubernetes cluster', description: 'Managed Kubernetes control plane + nodes.', icon: Container } },
  { prefix: 'aws_ecs', meta: { name: 'Container service', description: 'Runs containerized services without servers.', icon: Boxes } },
  { prefix: 'aws_ecr', meta: { name: 'Container registry', description: 'Private Docker image registry.', icon: Boxes } },
  { prefix: 'aws_instance', meta: { name: 'Compute VM', description: 'Virtual server (EC2).', icon: Server } },
  { prefix: 'aws_autoscaling', meta: { name: 'Auto-scaling group', description: 'Self-healing fleet of VMs.', icon: Layers } },
  { prefix: 'aws_launch_template', meta: { name: 'VM template', description: 'Blueprint for the VM fleet.', icon: Layers } },
  { prefix: 'aws_s3_bucket', meta: { name: 'Object storage', description: 'File & asset storage buckets.', icon: HardDrive } },
  { prefix: 'aws_s3', meta: { name: 'Object storage', description: 'File & asset storage.', icon: HardDrive } },
  { prefix: 'aws_lb_target_group', meta: { name: 'Target group', description: 'Pool of instances behind a load balancer.', icon: Network } },
  { prefix: 'aws_lb_listener', meta: { name: 'Listener', description: 'Port/protocol entry point for traffic.', icon: Network } },
  { prefix: 'aws_lb', meta: { name: 'Load balancer', description: 'Distributes traffic across healthy targets.', icon: Network } },
  { prefix: 'aws_alb', meta: { name: 'Load balancer', description: 'Distributes traffic across healthy targets.', icon: Network } },
  { prefix: 'aws_vpc', meta: { name: 'Network (VPC)', description: 'Private virtual network.', icon: Network } },
  { prefix: 'aws_subnet', meta: { name: 'Subnet', description: 'Network segment inside the VPC.', icon: Network } },
  { prefix: 'aws_internet_gateway', meta: { name: 'Internet gateway', description: 'Doorway between your VPC and the internet.', icon: Globe } },
  { prefix: 'aws_nat_gateway', meta: { name: 'NAT gateway', description: 'Outbound internet for private subnets.', icon: Globe } },
  { prefix: 'aws_route_table', meta: { name: 'Route table', description: 'Traffic routing rules.', icon: Network } },
  { prefix: 'aws_eip', meta: { name: 'Static IP', description: 'Persistent public IP address.', icon: Globe } },
  { prefix: 'aws_security_group', meta: { name: 'Firewall rules', description: 'Who can reach each resource.', icon: ShieldCheck } },
  { prefix: 'aws_iam', meta: { name: 'IAM roles & policies', description: 'Access permissions for services.', icon: KeyRound } },
  { prefix: 'aws_sqs', meta: { name: 'Queue', description: 'Message queue between services.', icon: MessagesSquare } },
  { prefix: 'aws_sns', meta: { name: 'Topics', description: 'Pub/sub notifications.', icon: MessagesSquare } },
  { prefix: 'aws_cloudfront', meta: { name: 'CDN', description: 'Fast edge caching for your content.', icon: Cloud } },
  { prefix: 'aws_route53', meta: { name: 'DNS', description: 'Domain names and DNS records.', icon: Globe } },
  { prefix: 'aws_lambda', meta: { name: 'Serverless function', description: 'Code that runs without servers.', icon: FunctionSquare } },
  { prefix: 'aws_kms', meta: { name: 'Secrets & keys', description: 'Encryption key management.', icon: Lock } },
  { prefix: 'aws_secretsmanager', meta: { name: 'Secrets & keys', description: 'Managed secret storage.', icon: Lock } },
  { prefix: 'aws_apigateway', meta: { name: 'API gateway', description: 'Managed HTTP APIs.', icon: Globe } },
  // --- GCP -----------------------------------------------------------------
  { prefix: 'google_compute_instance', meta: { name: 'Compute VM', description: 'Virtual server instance.', icon: Server } },
  { prefix: 'google_container_cluster', meta: { name: 'Kubernetes cluster', description: 'Managed Kubernetes (GKE).', icon: Container } },
  { prefix: 'google_storage_bucket', meta: { name: 'Object storage', description: 'File & asset storage buckets.', icon: HardDrive } },
  { prefix: 'google_sql_database_instance', meta: { name: 'Database', description: 'Managed relational database (Cloud SQL).', icon: Database } },
  { prefix: 'google_pubsub_topic', meta: { name: 'Topics', description: 'Pub/sub notifications.', icon: MessagesSquare } },
  { prefix: 'google_cloudfunctions', meta: { name: 'Serverless function', description: 'Code that runs without servers.', icon: FunctionSquare } },
  { prefix: 'google_dns_managed_zone', meta: { name: 'DNS', description: 'Domain names and DNS records.', icon: Globe } },
  // --- Azure ---------------------------------------------------------------
  { prefix: 'azurerm_mysql', meta: { name: 'Database', description: 'Managed MySQL database.', icon: Database } },
  { prefix: 'azurerm_postgresql', meta: { name: 'Database', description: 'Managed PostgreSQL database.', icon: Database } },
  { prefix: 'azurerm_mssql', meta: { name: 'Database', description: 'Managed SQL Server database.', icon: Database } },
  { prefix: 'azurerm_kubernetes_cluster', meta: { name: 'Kubernetes cluster', description: 'Managed Kubernetes (AKS).', icon: Container } },
  { prefix: 'azurerm_virtual_machine', meta: { name: 'Compute VM', description: 'Virtual server instance.', icon: Server } },
  { prefix: 'azurerm_storage_account', meta: { name: 'Object storage', description: 'Blob/file storage account.', icon: HardDrive } },
  { prefix: 'azurerm_key_vault', meta: { name: 'Secrets & keys', description: 'Managed secret storage.', icon: Lock } },
  { prefix: 'azurerm_virtual_network', meta: { name: 'Network (VNet)', description: 'Private virtual network.', icon: Network } },
  { prefix: 'azurerm_subnet', meta: { name: 'Subnet', description: 'Network segment inside the VNet.', icon: Network } },
];

const UNKNOWN_META: ServiceMeta = {
  name: 'Cloud resource',
  description: 'A resource defined by this configuration.',
  icon: Package,
};

/** Friendly metadata for one Terraform resource type (prefix match, else generic). */
export const describeServiceType = (type: string): ServiceMeta => {
  const lower = type.toLowerCase();
  for (const rule of SERVICE_CATALOG) {
    if (lower.startsWith(rule.prefix)) return rule.meta;
  }
  return UNKNOWN_META;
};

interface ServiceRow {
  key: string;
  type: string;
  name: string | null;
  meta: ServiceMeta;
}

/** Bounded, junk-tolerant resource rows (mirror of CompositeSpecCards.resourceRows). */
const toRows = (resources: unknown): { rows: ServiceRow[]; extra: number } => {
  const all: ServiceRow[] = [];
  if (Array.isArray(resources)) {
    resources.forEach((entry, idx) => {
      if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return;
      const record = entry as Record<string, unknown>;
      const rtype = record.type;
      if (typeof rtype !== 'string' || !rtype) return;
      const rawName = record.name;
      const name = typeof rawName === 'string' && rawName ? rawName : null;
      all.push({ key: `${rtype}.${name ?? idx}`, type: rtype, name, meta: describeServiceType(rtype) });
    });
  }
  const rows = all.slice(0, RESOURCE_CAP);
  return { rows, extra: Math.max(0, all.length - rows.length) };
};

/** Targets rendered `key=value`, sorted by key (same rule as component_plan_text). */
const targetChips = (targets: Record<string, unknown> | undefined): Array<{ key: string; value: string }> => {
  if (!targets) return [];
  return Object.keys(targets)
    .sort()
    .map((key) => ({ key, value: String(targets[key]) }));
};

const ToolBadge: React.FC<{ tool: string; tone?: 'orange' | 'amber' }> = ({ tool, tone = 'amber' }) => (
  <span
    className={`inline-flex items-center rounded-full px-2.5 py-1 text-xs font-bold uppercase tracking-wide border ${
      tone === 'orange'
        ? 'bg-orange-50 dark:bg-orange-950/40 text-orange-700 dark:text-orange-400 border-orange-200 dark:border-orange-900/40'
        : 'bg-amber-50 dark:bg-amber-950/40 text-amber-700 dark:text-amber-400 border-amber-200 dark:border-amber-900/40'
    }`}
  >
    {tool}
  </span>
);

const SummaryChip: React.FC<{ label: string; value: string }> = ({ label, value }) => (
  <span className="inline-flex items-baseline gap-1.5 rounded-full border border-amber-200/60 dark:border-amber-900/40 bg-white/70 dark:bg-slate-800/60 px-2.5 py-1">
    <span className="text-[10px] font-bold uppercase tracking-wide text-amber-700 dark:text-amber-400">{label}</span>
    <span className="text-xs font-semibold text-slate-900 dark:text-white">{value}</span>
  </span>
);

const ServiceCard: React.FC<{ row: ServiceRow }> = ({ row }) => {
  const Icon = row.meta.icon;
  return (
    <li
      data-testid={`service-card-${row.key}`}
      className="flex items-start gap-3 rounded-xl border border-amber-200/50 dark:border-amber-900/30 bg-white/80 dark:bg-slate-800/60 p-3"
    >
      <span className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-orange-100 dark:bg-orange-950/40 text-orange-600 dark:text-orange-400">
        <Icon size={18} />
      </span>
      <span className="min-w-0">
        <span className="block text-sm font-bold text-slate-900 dark:text-white">{row.meta.name}</span>
        <span className="block text-xs text-slate-600 dark:text-slate-400">{row.meta.description}</span>
        <span className="mt-1 block truncate font-mono text-[11px] text-slate-400 dark:text-slate-500">
          {row.type}
          {row.name ? `.${row.name}` : ''}
        </span>
      </span>
    </li>
  );
};

const ConfigurationBlock: React.FC<{ component: SpecComponent }> = ({ component }) => {
  const intent = typeof component.intent === 'string' && component.intent.trim() ? component.intent : null;
  const chips = targetChips(component.targets);
  return (
    <div className="rounded-lg border border-amber-100 dark:border-amber-900/30 bg-white/60 dark:bg-slate-800/40 p-3">
      <div className="flex items-center gap-2 mb-1.5">
        {component.id && (
          <span className="text-xs font-mono font-semibold text-slate-500 dark:text-slate-400">{component.id}</span>
        )}
        <ToolBadge tool={component.tool} />
      </div>
      {intent ? (
        <p className="text-sm text-slate-800 dark:text-slate-200">{intent}</p>
      ) : (
        <p className="text-xs italic text-slate-500 dark:text-slate-400">(no intent stated)</p>
      )}
      {chips.length > 0 && (
        <div className="flex flex-wrap gap-1.5 mt-2">
          {chips.map((chip) => (
            <span
              key={chip.key}
              data-testid={`cm-target-chip-${chip.key}`}
              className="rounded-full bg-slate-100 dark:bg-slate-700 px-2.5 py-1 text-xs font-medium text-slate-600 dark:text-slate-300"
            >
              {chip.key}={chip.value}
            </span>
          ))}
        </div>
      )}
    </div>
  );
};

export interface ServicesPlanCardsProps {
  /** Already-parsed spec payload (InlineReviewPanel gates via parseSpecPayload). */
  spec: ParsedSpec;
  /** Pretty raw JSON for the Technical-details disclosure. */
  rawText: string;
}

const ServicesPlanCards: React.FC<ServicesPlanCardsProps> = ({ spec, rawText }) => {
  const provider = typeof spec.provider === 'string' && spec.provider ? spec.provider : null;
  const region = typeof spec.region === 'string' && spec.region ? spec.region : null;
  const model = typeof spec.model === 'string' && spec.model ? spec.model : null;
  const { infra, cm } = useMemo(() => splitComponents(spec), [spec]);

  // Top-level resources project the opentofu component (backend _apply_projection);
  // fall back to the infra component's own list when the projection is absent.
  const resources = useMemo(() => {
    if (Array.isArray(spec.resources) && spec.resources.length > 0) return spec.resources;
    for (const comp of infra) {
      if (Array.isArray(comp.resources) && comp.resources.length > 0) return comp.resources;
    }
    return [];
  }, [spec, infra]);

  const { rows, extra } = useMemo(() => toRows(resources), [resources]);
  const totalResources = rows.length + extra;
  const pureCm = provider === 'existing-infrastructure' && infra.length === 0;

  return (
    <div data-testid="services-plan-cards" className="w-full space-y-4">
      {/* Summary chips — provider / region / model / counts. */}
      {(provider || region || model || totalResources > 0 || cm.length > 0) && (
        <div className="flex flex-wrap gap-1.5">
          {provider && <SummaryChip label="Provider" value={provider} />}
          {region && <SummaryChip label="Region" value={region} />}
          {model && <SummaryChip label="Model" value={model} />}
          {totalResources > 0 && (
            <SummaryChip label="Resources" value={String(totalResources)} />
          )}
          {cm.length > 0 && (
            <SummaryChip label="Config tools" value={cm.map((c) => c.tool).join(', ')} />
          )}
        </div>
      )}

      {/* Provisioning lane */}
      {!pureCm && (
        <section data-testid="services-lane-provisioning" className="rounded-xl border border-amber-200/60 dark:border-amber-900/40 bg-white/70 dark:bg-slate-800/60 p-4">
          <div className="flex items-center gap-2 mb-3">
            <Boxes size={16} className="text-orange-600 dark:text-orange-400" aria-hidden="true" />
            <h3 className="text-sm font-bold text-slate-900 dark:text-white">Services to be created</h3>
            <ToolBadge tool="opentofu" tone="orange" />
          </div>
          {rows.length > 0 ? (
            <>
              <ul className="grid gap-2 sm:grid-cols-2">
                {rows.map((row) => (
                  <ServiceCard key={row.key} row={row} />
                ))}
              </ul>
              {extra > 0 && (
                <p className="mt-2 text-xs font-semibold text-slate-500 dark:text-slate-400">
                  +{extra} more resource{extra === 1 ? '' : 's'} — see Technical details below.
                </p>
              )}
            </>
          ) : (
            <p className="text-xs italic text-slate-500 dark:text-slate-400">(no resources declared)</p>
          )}
        </section>
      )}

      {/* Configuration lane */}
      {cm.length > 0 && (
        <section data-testid="services-lane-configuration" className="rounded-xl border border-amber-200/60 dark:border-amber-900/40 bg-white/70 dark:bg-slate-800/60 p-4">
          <div className="flex items-center gap-2 mb-3">
            <Wrench size={16} className="text-amber-600 dark:text-amber-400" aria-hidden="true" />
            <h3 className="text-sm font-bold text-slate-900 dark:text-white">Configuration on servers</h3>
          </div>
          {pureCm && (
            <p className="mb-2 text-xs text-slate-600 dark:text-slate-400">
              Nothing new is provisioned — this request configures existing infrastructure.
            </p>
          )}
          <div className="space-y-2">
            {cm.map((component, idx) => (
              <ConfigurationBlock key={component.id || `comp-${idx}`} component={component} />
            ))}
          </div>
        </section>
      )}

      {totalResources === 0 && cm.length === 0 && (
        <p className="text-xs italic text-slate-500 dark:text-slate-400">(no usable components in this specification)</p>
      )}

      {/* Technical details — raw JSON stays one click away. */}
      <details className="mt-2 w-full">
        <summary className="cursor-pointer select-none text-xs font-semibold text-slate-500 dark:text-slate-400 hover:text-slate-600 dark:hover:text-slate-300">
          Technical details (raw JSON)
        </summary>
        <pre className="mt-2 bg-slate-900 rounded-lg p-3 text-xs font-mono text-slate-200 max-h-64 overflow-auto whitespace-pre-wrap break-words">
          {rawText}
        </pre>
      </details>
    </div>
  );
};

export default ServicesPlanCards;
