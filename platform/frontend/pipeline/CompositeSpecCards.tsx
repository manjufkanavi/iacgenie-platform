// SPDX-License-Identifier: MPL-2.0
/**
 * Card P2.2 — two labeled spec cards for composite sessions.
 *
 * Rendered by InlineReviewPanel ONLY when `isCompositeSpec(parsed)` holds;
 * legacy flat specs keep the historical SpecSummary path byte-for-byte.
 *
 *   Card A "Provisioning" — OpenTofu badge, provider fact and the bounded
 *     `type.name` resource rows from the top-level `resources` projection
 *     (backend guarantees the projection: spec_components._apply_projection).
 *   Card B "Configuration" — one block per CM component: tool badge, intent
 *     text and `key=value` target chips (sorted keys, matching the backend
 *     `component_plan_text` ordering rule).
 */
import React from 'react';
import { Boxes, Wrench } from 'lucide-react';
import type { ParsedSpec, SpecComponent } from './compositeSpec';
import { splitComponents } from './compositeSpec';

/** Cap mirroring `spec_components._PLAN_RESOURCE_CAP` (backend convention). */
const RESOURCE_CAP = 12;

interface ResourceRow {
  /** `type.name` when a name exists, bare type otherwise. */
  label: string;
}

/** Bounded `type.name` list mirroring `_resource_summary` (junk entries skipped). */
const resourceRows = (resources: unknown): { rows: ResourceRow[]; extra: number } => {
  const labels: string[] = [];
  if (Array.isArray(resources)) {
    for (const entry of resources) {
      if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue;
      const record = entry as Record<string, unknown>;
      const rtype = record.type;
      if (typeof rtype !== 'string' || !rtype) continue;
      const name = record.name;
      labels.push(typeof name === 'string' && name ? `${rtype}.${name}` : rtype);
    }
  }
  const rows = labels.slice(0, RESOURCE_CAP).map((label) => ({ label }));
  return { rows, extra: Math.max(0, labels.length - rows.length) };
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

const ProvisioningCard: React.FC<{ spec: ParsedSpec }> = ({ spec }) => {
  const provider = typeof spec.provider === 'string' ? spec.provider : null;
  const { rows, extra } = resourceRows(spec.resources);

  return (
    <div
      data-testid="composite-card-provisioning"
      className="rounded-xl border border-amber-200/60 dark:border-amber-900/40 bg-white/70 dark:bg-slate-800/60 p-4"
    >
      <div className="flex items-center gap-2 mb-3">
        <Boxes size={16} className="text-orange-600 dark:text-orange-400" aria-hidden="true" />
        <h3 className="text-sm font-bold text-slate-900 dark:text-white">Provisioning</h3>
        <ToolBadge tool="opentofu" tone="orange" />
      </div>

      {provider && (
        <p className="text-xs text-slate-600 dark:text-slate-400 mb-2">
          Provider:{' '}
          <span className="font-semibold text-slate-800 dark:text-slate-200">{provider}</span>
        </p>
      )}

      {rows.length > 0 ? (
        <ul className="space-y-1">
          {rows.map((row) => (
            <li
              key={row.label}
              className="font-mono text-xs text-slate-800 dark:text-slate-200 bg-slate-50 dark:bg-slate-900/60 rounded px-2 py-1"
            >
              {row.label}
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-xs italic text-slate-500 dark:text-slate-400">(no resources declared)</p>
      )}
      {extra > 0 && (
        <p className="mt-1.5 text-xs font-semibold text-slate-500 dark:text-slate-400">
          +{extra} more
        </p>
      )}
    </div>
  );
};

const ConfigurationBlock: React.FC<{ component: SpecComponent }> = ({ component }) => {
  const intent = typeof component.intent === 'string' && component.intent.trim()
    ? component.intent
    : null;
  const chips = targetChips(component.targets);

  return (
    <div className="rounded-lg border border-amber-100 dark:border-amber-900/30 bg-white/60 dark:bg-slate-800/40 p-3">
      <div className="flex items-center gap-2 mb-1.5">
        {component.id && (
          <span className="text-xs font-mono font-semibold text-slate-500 dark:text-slate-400">
            {component.id}
          </span>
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

const ConfigurationCard: React.FC<{ components: SpecComponent[] }> = ({ components }) => (
  <div
    data-testid="composite-card-configuration"
    className="rounded-xl border border-amber-200/60 dark:border-amber-900/40 bg-white/70 dark:bg-slate-800/60 p-4"
  >
    <div className="flex items-center gap-2 mb-3">
      <Wrench size={16} className="text-amber-600 dark:text-amber-400" aria-hidden="true" />
      <h3 className="text-sm font-bold text-slate-900 dark:text-white">Configuration</h3>
    </div>
    <div className="space-y-2">
      {components.map((component, idx) => (
        <ConfigurationBlock key={component.id || `comp-${idx}`} component={component} />
      ))}
    </div>
  </div>
);

export interface CompositeSpecCardsProps {
  /** Already-parsed spec payload (InlineReviewPanel gates on isCompositeSpec). */
  spec: ParsedSpec;
}

const CompositeSpecCards: React.FC<CompositeSpecCardsProps> = ({ spec }) => {
  const { infra, cm } = splitComponents(spec);

  return (
    <div data-testid="composite-spec-cards" className="w-full grid md:grid-cols-2 gap-4">
      <ProvisioningCard spec={spec} />
      <ConfigurationCard components={cm.length > 0 ? cm : []} />
      {infra.length === 0 && cm.length === 0 && (
        <p className="text-xs italic text-slate-500 dark:text-slate-400">(no usable components)</p>
      )}
    </div>
  );
};

export default CompositeSpecCards;
