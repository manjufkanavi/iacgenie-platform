// SPDX-License-Identifier: MPL-2.0
/**
 * Single source of truth for USER-FACING vocabulary (EVOLUTION-PLAN §5 U1.3).
 *
 * One glossary, five canonical nouns:
 *   Project     – the container that owns runs, generations and environments.
 *   Run         – one pipeline execution (what older copy called a "Workflow"/"Pipeline").
 *   Session     – a generation session living inside a run.
 *   Generation  – the produced code artefact.
 *   Environment – the target a generation is planned/applied against.
 *
 * SCOPE RULE: this module governs COPY ONLY. Identifiers, component names,
 * file names and ROUTES intentionally keep their historical spelling
 * (`/pipelines`, `workflowService`, `PipelineDetailView`, ...) because URLs and
 * public APIs must stay stable. Change words, never symbols.
 */

export const CANONICAL_TERMS = ['Project', 'Run', 'Session', 'Generation', 'Environment'] as const;

export type CanonicalTerm = (typeof CANONICAL_TERMS)[number];

/** term -> one-line definition rendered by GlossaryTooltip and the Docs page. */
export const GLOSSARY: Record<string, string> = {
  Project: 'A container for your infrastructure work: runs, generations, environments and members.',
  Run: 'One end-to-end pipeline execution, from prompt to reviewed plan. Previously called a workflow or pipeline.',
  Session: 'A generation session inside a run — one continuous conversation with the agent.',
  Generation: 'The code artefact a run produces (Terraform/OpenTofu, Docker, Kubernetes).',
  Environment: 'The target a generation is planned and applied against (dev, staging, prod).',
};

/**
 * Legacy synonym -> canonical term, for codemod-style sweeps over copy strings.
 * INVARIANT asserted by tests/glossary.test.ts: no alias maps onto itself.
 */
export const TERMINOLOGY: Record<string, string> = {
  Workflow: 'Run',
  Workflows: 'Runs',
  Pipeline: 'Run',
  Pipelines: 'Runs',
  'Pipeline Dashboard': 'Runs',
  'Pipeline Detail': 'Run Detail',
  Workspace: 'Project',
  Workspaces: 'Projects',
};

/** Rewrites legacy nouns inside a copy string. Pure + deterministic. */
export function normalizeTerminology(copy: string): string {
  if (!copy) return copy;
  let out = copy;
  // Longest alias first so "Pipeline Dashboard" wins over "Pipeline".
  const aliases = Object.keys(TERMINOLOGY).sort((a, b) => b.length - a.length);
  for (const alias of aliases) {
    out = out.replace(new RegExp(`\\b${alias}\\b`, 'g'), TERMINOLOGY[alias]);
  }
  return out;
}

export default GLOSSARY;
