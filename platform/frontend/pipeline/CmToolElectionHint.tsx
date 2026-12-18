// SPDX-License-Identifier: MPL-2.0
/**
 * P5.1 — Proactive CM-tool election hint for the HUMAN_REVIEW gate.
 *
 * When a composite spec declares configuration-management components but the
 * project default (`projects.cm_tool`) is still 'none', the backend gate
 * (`_enforce_cm_tool_gate`) refuses approval with 409 CM_TOOL_REQUIRED. This
 * hint surfaces that mismatch BEFORE the user clicks Approve: one click saves
 * the elected tool as the project default (existing PUT /api/projects verb)
 * and the request continues.
 *
 * LEGACY ZERO-DIFF: {@link electionNeeded} only fires when the spec is
 * composite AND declares a CM component AND the project default is 'none' —
 * flat/legacy specs never satisfy the first predicate.
 */
import React from 'react';
import { ServerCog } from 'lucide-react';
import Card from '../ui/Card';
import { isCompositeSpec, primaryCmTool, type ParsedSpec, type SpecCmTool } from './compositeSpec';

const CM_TOOL_CHOICES: readonly SpecCmTool[] = ['ansible', 'chef', 'puppet'];

/**
 * Pure predicate: the declared CM tool the project must elect, or null when no
 * election is needed. Mirrors the backend fallback rule — the spec wins when it
 * declares a tool; the project election is only the fallback, so a 'none'
 * project default blocks a CM-declaring request at the gate.
 */
export const electionNeeded = (
  parsed: ParsedSpec | null | undefined,
  projectCmTool: string | undefined,
): SpecCmTool | null => {
  if (!isCompositeSpec(parsed)) return null;
  const declared = primaryCmTool(parsed);
  if (!declared) return null;
  return !projectCmTool || projectCmTool === 'none' ? declared : null;
};

export interface CmToolElectionHintProps {
  /** Tool the spec declares (from primaryCmTool(refinedSpec)). */
  declaredTool: SpecCmTool;
  /** hasProjectEditAccess(projectId) — read-only users see guidance, not pickers. */
  canEdit: boolean;
  saving: boolean;
  onElect: (tool: SpecCmTool) => void;
  onOpenSettings: () => void;
}

/** Badge visual language copied from CompositeSpecCards' ToolBadge (amber tone). */
const DeclaredToolBadge: React.FC<{ tool: SpecCmTool }> = ({ tool }) => (
  <span
    data-testid="cm-election-hint-declared-badge"
    className="inline-flex items-center rounded-full px-2.5 py-1 text-xs font-bold uppercase tracking-wide border bg-amber-50 dark:bg-amber-950/40 text-amber-700 dark:text-amber-400 border-amber-200 dark:border-amber-900/40"
  >
    {tool}
  </span>
);

const CmToolElectionHint: React.FC<CmToolElectionHintProps> = ({
  declaredTool,
  canEdit,
  saving,
  onElect,
  onOpenSettings,
}) => (
  <Card
    data-testid="cm-election-hint"
    className="border-amber-300/70 dark:border-amber-500/40 bg-amber-50/60 dark:bg-amber-950/20"
  >
    <div className="flex items-start gap-3">
      <ServerCog size={18} className="mt-0.5 shrink-0 text-amber-600 dark:text-amber-400" aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-sm font-semibold text-amber-900 dark:text-amber-200">
            This request also needs configuration management
          </h3>
          <DeclaredToolBadge tool={declaredTool} />
        </div>
        <p className="mt-1 text-sm text-amber-800 dark:text-amber-300">
          Detected component: <span className="font-semibold">{declaredTool}</span>. This project's
          default is <span className="font-semibold">None</span>, so approval is blocked until you
          elect a tool. Pick one below — it is saved as the project default and the request
          continues automatically.
        </p>
        {!canEdit && (
          <p
            className="mt-2 text-xs text-amber-700 dark:text-amber-300"
            data-testid="cm-election-hint-readonly"
          >
            You have read-only access — ask a project owner to elect a tool in Settings.
          </p>
        )}
        <div className="mt-3 flex flex-wrap items-center gap-2">
          {CM_TOOL_CHOICES.map((tool) => (
            <button
              key={tool}
              type="button"
              disabled={!canEdit || saving}
              data-testid={`cm-election-hint-tool-${tool}`}
              onClick={() => onElect(tool)}
              className="min-h-[44px] rounded-xl border border-amber-300 bg-white px-4 py-2 text-sm font-semibold text-amber-900 hover:border-amber-500 disabled:cursor-not-allowed disabled:opacity-60 dark:border-amber-700 dark:bg-slate-800 dark:text-amber-200"
            >
              {saving ? 'Saving…' : `Use ${tool}`}
            </button>
          ))}
        </div>
        <button
          type="button"
          data-testid="cm-election-hint-settings"
          onClick={onOpenSettings}
          className="mt-3 text-xs font-semibold text-brand-primary hover:underline"
        >
          Manage in Settings →
        </button>
      </div>
    </div>
  </Card>
);

export default CmToolElectionHint;
