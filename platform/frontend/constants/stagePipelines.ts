// SPDX-License-Identifier: MPL-2.0
/**
 * stagePipelines — declarative, tool-aware stage pipeline catalog (card T2).
 *
 * Replaces the hardcoded OpenTofu-only metadata that used to live in
 * ui/PipelineGraph.tsx (STAGE_META) and hooks/useTofuStages.ts (STAGE_ORDER /
 * LABELS / BACKEND_STAGE / PREREQUISITE). One horizontal stage track is
 * rendered per active tool: the infra (OpenTofu) track always, plus a CM
 * track when the project elects ansible/chef/puppet.
 *
 * Honesty rules (hard):
 *  - Every glyph/cmd/detail string for opentofu is copied VERBATIM from the
 *    approved visual mock so rendering stays byte-identical to P3a.
 *  - A stage with availability:'unavailable' can never report success; its
 *    availabilityNote is the verbatim reason surfaced in UI + gates.
 *  - CM live execution endpoints land with Card 5 — until then the 'cm'
 *    runner surfaces honest locked/unavailable states, never fake success.
 *
 * Approved CM glyph set (neutral, consistent with the opentofu set):
 *   '{ }'  formatting/lint-style stages (ansible lint, chef cookstyle)
 *   '▸'    syntax/plan-style stages      (ansible syntax-check, chef test, puppet plan)
 *   '✓'    validation/check stages       (ansible check, puppet validate)
 *   '↺'    terminal apply/deploy stages  (ansible deploy, chef converge, puppet apply)
 */

export type ToolId = 'opentofu' | 'ansible' | 'chef' | 'puppet';
export type StageRunnerKind = 'tofu' | 'cm';

export interface StageDef {
  /** UI stage id, unique within a pipeline. */
  id: string;
  /** Chip label ("Format", "Syntax check", ...). */
  label: string;
  /** Command string shown in chip tooltip / detail. */
  cmd: string;
  /** Chip glyph — EXACT strings from STAGE_META for opentofu. */
  glyph: string;
  /** Inline detail prose (STAGE_META.detail for opentofu). */
  detail: string;
  tool: ToolId;
  /** 'tofu' → POST /api/tofu/{sid}/{stage}; 'cm' → CM adapter. */
  runner: StageRunnerKind;
  /** Server stage name when it differs from id (opentofu only: format↔fmt). */
  backendStage?: string;
  /** Eligible ids that must ALL be 'success' (generalizes the single-parent chain). */
  prerequisites: string[];
  /** SIM watermark badge on success (apply/deploy/converge). */
  simFlag?: boolean;
  /** Human-gate node (apply/deploy) — panel confirm modal. */
  requiresApproval?: boolean;
  /** Default 'available'. */
  availability?: 'available' | 'unavailable';
  /** Verbatim honest reason when unavailable. */
  availabilityNote?: string;
}

const tofu = (
  id: string,
  label: string,
  glyph: string,
  cmd: string,
  detail: string,
  prerequisites: string[],
  extra: Partial<StageDef> = {}
): StageDef => ({
  id,
  label,
  glyph,
  cmd,
  detail,
  tool: 'opentofu',
  runner: 'tofu',
  prerequisites,
  ...extra,
});

const cm = (
  tool: Exclude<ToolId, 'opentofu'>,
  id: string,
  label: string,
  glyph: string,
  cmd: string,
  detail: string,
  prerequisites: string[],
  extra: Partial<StageDef> = {}
): StageDef => ({
  id,
  label,
  glyph,
  cmd,
  detail,
  tool,
  runner: 'cm',
  prerequisites,
  ...extra,
});

export const STAGE_PIPELINES: Record<ToolId, StageDef[]> = {
  // Ids/labels/glyphs/cmd/details copied verbatim from STAGE_META
  // (ui/PipelineGraph.tsx) + LABELS/BACKEND_STAGE (hooks/useTofuStages.ts).
  opentofu: [
    tofu(
      'format',
      'Format',
      '{ }',
      'tofu fmt -recursive ./tofu',
      'Deterministic formatter — no AI. Rewrites whitespace/alignment so the next stages diff cleanly.',
      [],
      { backendStage: 'fmt' }
    ),
    tofu(
      'init',
      'Init',
      '⤓',
      'tofu init -backend=false',
      'Resolves providers & modules into .terraform. Backend skipped — sandbox session holds state.',
      ['format']
    ),
    tofu(
      'validate',
      'Validate',
      '✓',
      'tofu validate -json',
      'G1 syntax gate. Parses HCL + checks types/references. Errors map to exact editor lines.',
      ['init']
    ),
    tofu(
      'security',
      'Security',
      '🛡',
      'trivy config + checkov -d .',
      'G2 shift-left gate. trivy config + checkov (+ conftest policies). Findings become Problems with Fix-with-AI.',
      ['validate']
    ),
    tofu(
      'plan',
      'Plan',
      '▤',
      'tofu plan -out=tfplan',
      'Produces a reviewable resource table bound to a sha256. Nothing changes yet.',
      ['security']
    ),
    tofu(
      'apply',
      'Apply',
      '⇪',
      'tofu apply tfplan · floci-native',
      'Deploys to Floci — SIMULATED provider. Never touches real cloud. Publishes tfstate outputs → CM inventory.',
      ['plan'],
      { simFlag: true, requiresApproval: true }
    ),
  ],
  ansible: [
    cm(
      'ansible',
      'syntax-check',
      'Syntax check',
      '▸',
      'ansible-playbook --syntax-check',
      'Parses every playbook/role without executing anything. Fastest possible signal that the tree loads.',
      []
    ),
    cm(
      'ansible',
      'lint',
      'Lint',
      '{ }',
      'ansible-lint',
      'Style + safety lint (ansible-lint). Findings surface as non-blocking advisories in the Problems pane.',
      ['syntax-check']
    ),
    cm(
      'ansible',
      'check',
      'Check',
      '✓',
      'ansible-playbook --check --diff',
      'Dry-run mode: reports the change set without touching targets. Nothing is converged yet.',
      ['lint']
    ),
    cm(
      'ansible',
      'deploy',
      'Deploy',
      '↺',
      'sandbox converge · verify',
      'Converges the sandbox inventory, then verifies reachability. Requires human approval before it runs.',
      ['check'],
      { simFlag: true, requiresApproval: true }
    ),
  ],
  chef: [
    cm(
      'chef',
      'cookstyle',
      'Cookstyle',
      '{ }',
      'cookstyle',
      'Rubocop-based cookbook style check. Findings surface as non-blocking advisories in the Problems pane.',
      []
    ),
    cm(
      'chef',
      'test',
      'Test',
      '▸',
      'inspec',
      'InSpec compliance profile run over the converged node.',
      ['cookstyle'],
      {
        availability: 'unavailable',
        availabilityNote:
          'inspec is not present in the pinned sandbox image — this stage cannot run; it will never report success.',
      }
    ),
    cm(
      'chef',
      'converge',
      'Converge',
      '↺',
      'chef-client local mode',
      'Local-mode convergence of the cookbook graph against the sandbox. Prerequisite chain deliberately skips the unavailable Test stage.',
      ['cookstyle'],
      { simFlag: true, requiresApproval: true }
    ),
  ],
  puppet: [
    cm(
      'puppet',
      'validate',
      'Validate',
      '✓',
      'puppet parser validate',
      'Puppet parser gate — manifests/templates must parse before anything else runs.',
      []
    ),
    cm(
      'puppet',
      'plan',
      'Plan',
      '▸',
      'bolt plan show --noop',
      'No-op Bolt plan preview. Reports the intended change set without applying anything.',
      ['validate']
    ),
    cm(
      'puppet',
      'apply',
      'Apply',
      '↺',
      'puppet apply --detailed-exitcodes',
      'Applies the catalog against the sandbox with detailed exit codes. Requires human approval before it runs.',
      ['plan'],
      { simFlag: true, requiresApproval: true }
    ),
  ],
};

/** Track headers per tool (uppercase titles rendered by StageRunner). */
export const TRACK_TITLES: Record<ToolId, { title: string; subtitle: string }> = {
  opentofu: { title: 'INFRA · OPENTOFU', subtitle: 'provisioning track' },
  ansible: { title: 'CONFIGURE · ANSIBLE', subtitle: 'configuration-management track' },
  chef: { title: 'CONFIGURE · CHEF', subtitle: 'configuration-management track' },
  puppet: { title: 'CONFIGURE · PUPPET', subtitle: 'configuration-management track' },
};

export function getPipeline(tool: ToolId): StageDef[] {
  return STAGE_PIPELINES[tool];
}

const CM_TOOLS: ReadonlyArray<string> = ['ansible', 'chef', 'puppet'];

/**
 * Infra track first, plus a CM track iff cmTool maps to ansible|chef|puppet.
 * 'none'/unknown/null → infra track only.
 */
export function resolvePipeline(
  cmTool: string | null | undefined
): Array<{ tool: ToolId; stages: StageDef[] }> {
  const tracks: Array<{ tool: ToolId; stages: StageDef[] }> = [
    { tool: 'opentofu', stages: STAGE_PIPELINES.opentofu },
  ];
  if (cmTool && CM_TOOLS.includes(cmTool)) {
    tracks.push({ tool: cmTool as ToolId, stages: STAGE_PIPELINES[cmTool as ToolId] });
  }
  return tracks;
}

export default STAGE_PIPELINES;
