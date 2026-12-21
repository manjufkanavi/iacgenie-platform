// SPDX-License-Identifier: MPL-2.0
/**
 * IdeWorkspaceShell — assembles the approved "AI Infra IDE v2" workspace
 * (design reference: /Users/manjunathkanavi/.hermes/cache/scratch/iacgenie-monaco-ai-ide-v2.html).
 *
 * Mock structure reproduced here:
 *   header#topbar  → <IdeTopBar/>      (brand · session pill · CLOUD seg · CONFIG seg · model chip · theme)
 *   div#grid       → flex row:
 *     section#center (children = MonacoWorkspacePanel: tabs/editor/problems/pipeline)
 *     aside#aiPanel → <AiSidePanel/>   (CONTEXT-AWARE chips · AI ACTION TRAIL · Ask composer)
 *
 * Props-driven only — no fetching, no store access inside this component, so it
 * stays unit-testable and reusable at every MonacoWorkspacePanel embed point.
 */
import React from 'react';
import IdeTopBar, { IdeTopBarProps } from './IdeTopBar';
import AiSidePanel, { IdeAuditLine } from './AiSidePanel';

interface IdeWorkspaceShellProps {
  /** Sizing/layout classes for the outer frame (height, borders, rounding). */
  className?: string;
  topBar: Omit<IdeTopBarProps, 'className'>;
  /**
   * Right AI rail. Omit (or pass undefined) for narrow column embeds where the
   * 340px rail would squeeze the editor — the top bar still renders.
   */
  sidePanel?: {
    ctxChips?: string[];
    auditLines?: IdeAuditLine[];
    onAsk?: (prompt: string) => void;
    askDisabled?: boolean;
    askLoading?: boolean;
  };
  children: React.ReactNode;
}

const IdeWorkspaceShell: React.FC<IdeWorkspaceShellProps> = ({
  className = '',
  topBar,
  sidePanel,
  children,
}) => {
  return (
    <div
      className={`flex flex-col min-h-0 overflow-hidden bg-slate-50 dark:bg-gray-900 ${className}`}
      data-testid="ide-workspace-shell"
    >
      <IdeTopBar {...topBar} />
      <div className="flex flex-1 min-h-0">
        {/* section#center — the existing workspace panel (tabs, editor, problems, pipeline) */}
        <div className="flex-1 min-w-0 flex flex-col min-h-0">{children}</div>
        {/* aside#aiPanel — hidden on narrow viewports; the mock is a desktop IDE */}
        {sidePanel && (
          <AiSidePanel
            className="hidden lg:flex w-[340px] shrink-0"
            ctxChips={sidePanel.ctxChips}
            auditLines={sidePanel.auditLines}
            onAsk={sidePanel.onAsk}
            askDisabled={sidePanel.askDisabled}
            askLoading={sidePanel.askLoading}
          />
        )}
      </div>
    </div>
  );
};

export default IdeWorkspaceShell;