// SPDX-License-Identifier: MPL-2.0
/**
 * IdeWorkspaceShell — 5-region IDE frame (T1 chrome skeleton).
 *
 * Layout regions:
 *   1. Topbar (48px)       — <IdeTopBar/>
 *   2. Sidebar (220px)     — file tree / navigation (left)
 *   3. Editor + AI rail    — main content + 340px right panel (hidden < lg)
 *   4. Bottom dock         — resizable terminal/output (264px default, 120px min)
 *   5. Statusbar (24px)    — connection/stage/file info
 *
 * Props-driven only — no fetching, no store access inside this component.
 */
import React from 'react';
import IdeTopBar from './IdeTopBar';
import AiSidePanel, { RailPlanSummary } from './AiSidePanel';
import type { StageFixProposalSummary } from '../services/stageFixService';
import BottomDock from './BottomDock';
import StatusBar, { StatusBarProps } from './StatusBar';

/** Inline topbar props shape (IdeTopBar does not export its interface). */
interface IdeTopBarShape {
  projectName?: string;
  jobId?: string;
  provider?: string;
  onProviderChange?: (provider: string) => void;
  cmTool?: string;
  onOpenCmSettings?: () => void;
  modelName?: string;
  compact?: boolean;
  // T4: write-through selector props passed straight to IdeTopBar.
  projectId?: string;
  hasLiveSession?: boolean;
  onCmToolChange?: (tool: string) => void;
}

export interface IdeWorkspaceShellProps {
  /** Sizing/layout classes for the outer frame. */
  className?: string;
  topBar: Omit<IdeTopBarShape, 'className'>;
  /**
   * Right AI rail (340px). Hidden below lg breakpoint automatically.
   * Omit for narrow embeds.
   */
  sidePanel?: {
    ctxChips?: string[];
    /** T8: structured stage-fix loop chips forwarded to <AiSidePanel/>. */
    stageFixProposals?: StageFixProposalSummary[];
    /** T10: conversation rail rows (user asks + honest system notices). */
    conversation?: Array<{ id: string; role: 'user' | 'system'; text: string }>;
    /** T10: tofu plan summary chips + approval pill (null/absent ⇒ hidden). */
    planSummary?: RailPlanSummary | null;
    onAsk?: (prompt: string) => void;
    askDisabled?: boolean;
    askLoading?: boolean;
  };
  /** Left sidebar content (file tree, navigation). Rendered at 220px width. */
  sidebar?: React.ReactNode;
  /** Bottom dock content (terminal, output, problems). */
  bottomDock?: {
    children?: React.ReactNode;
    tabs?: string[];
    activeTab?: number;
    onTabChange?: (index: number) => void;
    defaultCollapsed?: boolean;
  };
  /** Status bar configuration. Omit to hide the status bar. */
  statusBar?: Omit<StatusBarProps, 'className'> | false;
  /** Main editor content (MonacoWorkspacePanel or similar). */
  children: React.ReactNode;
}

const IdeWorkspaceShell: React.FC<IdeWorkspaceShellProps> = ({
  className = '',
  topBar,
  sidePanel,
  sidebar,
  bottomDock,
  statusBar,
  children,
}) => {
  return (
    <div
      className={`flex flex-col min-h-0 overflow-hidden ${className}`}
      style={{ background: 'var(--theme-editor-bg)' }}
      data-testid="ide-workspace-shell"
    >
      {/* Region 1: Topbar (48px) */}
      <IdeTopBar {...topBar} />

      {/* Regions 2-4: Main body */}
      <div className="flex flex-1 min-h-0">
        {/* Region 2: Sidebar (220px) — hidden on small screens */}
        {sidebar && (
          <aside
            className="hidden md:flex w-[220px] shrink-0 flex-col min-h-0 overflow-y-auto"
            style={{
              background: 'var(--theme-sidebar-bg)',
              borderRight: '1px solid var(--theme-sidebar-border)',
            }}
            data-testid="ide-sidebar"
            aria-label="IDE sidebar"
          >
            {sidebar}
          </aside>
        )}

        {/* Region 3+4: Editor area + bottom dock */}
        <div className="flex flex-1 min-w-0 flex-col min-h-0">
          {/* Editor content */}
          <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
            {children}
          </div>

          {/* Region 4: Bottom dock (resizable) */}
          {bottomDock && (
            <BottomDock
              tabs={bottomDock.tabs}
              activeTab={bottomDock.activeTab}
              onTabChange={bottomDock.onTabChange}
              defaultCollapsed={bottomDock.defaultCollapsed}
            >
              {bottomDock.children}
            </BottomDock>
          )}
        </div>

        {/* Region 3 (right): AI rail (340px) — hidden below lg */}
        {sidePanel && (
          <AiSidePanel
            className="hidden lg:flex w-[340px] shrink-0"
            ctxChips={sidePanel.ctxChips}
            stageFixProposals={sidePanel.stageFixProposals}
            conversation={sidePanel.conversation}
            planSummary={sidePanel.planSummary}
            onAsk={sidePanel.onAsk}
            askDisabled={sidePanel.askDisabled}
            askLoading={sidePanel.askLoading}
          />
        )}
      </div>

      {/* Region 5: Statusbar (24px) */}
      {statusBar !== false && (
        <StatusBar {...(statusBar || {})} />
      )}
    </div>
  );
};

export default IdeWorkspaceShell;