// SPDX-License-Identifier: MPL-2.0
/**
 * IdeWorkspaceShell — 5-region IDE frame (T1 chrome skeleton; T9 finalized).
 *
 * Composition order (T9, campaign "IDE Pro" — unchanged from T1, now FINAL):
 *   1. Topbar (48px)          — <IdeTopBar/>
 *   2. Activity bar (48px)    — <ActivityBar/>, leftmost, only when `activityBar` supplied
 *   3. Sidebar host (220px)   — `sidebarPanel` slot (activity-panel swap) OR legacy `sidebar`
 *   4. Center column          — Runbar + editor children (hosts pass their own chrome),
 *                               then the bottom dock ([Terminal|Problems|Security|Output])
 *   5. Legacy AI rail (340px) — <AiSidePanel/>, kept for the compact mounts (plan R6)
 *   6. Statusbar (24px)       — connection/stage/file info
 *
 * Props-driven only — no fetching, no store access inside this component.
 */
import React, { useState } from 'react';
import { Sparkles, Inbox, Layers, PanelRightClose } from 'lucide-react';
import IdeTopBar from './IdeTopBar';
import AiSidePanel, { RailPlanSummary } from './AiSidePanel';
import type { StageFixProposalSummary } from '../services/stageFixService';
import BottomDock from './BottomDock';
import StatusBar, { StatusBarProps } from './StatusBar';
import ActivityBar, { ActivityBarItem } from './ide/ActivityBar';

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

/** T1: rich bottom-dock tab descriptor (accepted alongside legacy string[]). */
export interface DockTabSpec {
  /** Stable id for the tab. */
  id: string;
  /** Tab-bar label. */
  label: string;
  /** Optional leading icon node. */
  icon?: React.ReactNode;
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
  /**
   * T1: swappable sidebar host. When present it REPLACES the legacy `sidebar`
   * content inside the same 220px aside; when absent the legacy `sidebar`
   * branch renders exactly as before.
   */
  sidebarPanel?: React.ReactNode;
  /**
   * T1: leftmost 48px activity rail. When absent, nothing extra renders and
   * the legacy layout is untouched.
   */
  activityBar?: {
    items: ActivityBarItem[];
    activeId: string | null;
    onSelect: (id: string) => void;
  };
  /** Bottom dock content (terminal, output, problems). */
  bottomDock?: {
    children?: React.ReactNode;
    /** Legacy string labels, or T1 rich {id,label,icon?} descriptors. */
    tabs?: string[] | DockTabSpec[];
    activeTab?: number;
    onTabChange?: (index: number) => void;
    defaultCollapsed?: boolean;
  };
  /** Status bar configuration. Omit to hide the status bar. */
  statusBar?: Omit<StatusBarProps, 'className'> | false;
  /** Main editor content (MonacoWorkspacePanel or similar). */
  children: React.ReactNode;
  /** T11: collapsed-rail Jump → Problems dock pane. Optional (unwired in GeneratorUI). */
  onRailProblemsJump?: () => void;
  /** T11: collapsed-rail Jump → pipeline ribbon. Optional (unwired in GeneratorUI). */
  onRailRibbonJump?: () => void;
}

const IdeWorkspaceShell: React.FC<IdeWorkspaceShellProps> = ({
  className = '',
  topBar,
  sidePanel,
  sidebar,
  sidebarPanel,
  activityBar,
  bottomDock,
  statusBar,
  children,
  onRailProblemsJump,
  onRailRibbonJump,
}) => {
  // T11: shell-local AI rail collapse state (AiSidePanel itself is untouched).
  const [railCollapsed, setRailCollapsed] = useState(false);

  // T1: rich dock tabs ({id,label,icon?}[]) are normalized to legacy label
  // strings so BottomDock's byte-identical legacy path keeps working; legacy
  // string[] input passes through untouched (undefined stays undefined).
  const dockTabLabels: string[] | undefined =
    Array.isArray(bottomDock?.tabs) &&
    bottomDock.tabs.length > 0 &&
    typeof bottomDock.tabs[0] !== 'string'
      ? (bottomDock.tabs as DockTabSpec[]).map((tab) => tab.label)
      : (bottomDock?.tabs as string[] | undefined);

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
        {/* Region 0 (T1): Activity bar (48px) — leftmost rail, only when supplied. */}
        {activityBar && (
          <ActivityBar
            items={activityBar.items}
            activeId={activityBar.activeId}
            onSelect={activityBar.onSelect}
          />
        )}

        {/* Region 2: Sidebar (220px) — hidden on small screens */}
        {/* T1: `sidebarPanel` replaces the legacy `sidebar` content when
            present; otherwise the legacy branch renders unchanged. */}
        {sidebarPanel != null ? (
          <aside
            className="hidden md:flex w-[220px] shrink-0 flex-col min-h-0 overflow-y-auto"
            style={{
              background: 'var(--theme-sidebar-bg)',
              borderRight: '1px solid var(--theme-sidebar-border)',
            }}
            data-testid="ide-sidebar"
            aria-label="IDE sidebar"
          >
            {sidebarPanel}
          </aside>
        ) : (
          sidebar && (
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
          )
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
              tabs={dockTabLabels}
              activeTab={bottomDock.activeTab}
              onTabChange={bottomDock.onTabChange}
              defaultCollapsed={bottomDock.defaultCollapsed}
            >
              {bottomDock.children}
            </BottomDock>
          )}
        </div>

        {/* Region 3 (right): AI rail (340px) — hidden below lg.
            T11: collapsible to a 48px icon rail (shell-local state). */}
        {sidePanel && railCollapsed && (
          <div
            data-testid="ai-rail-collapsed"
            className="hidden lg:flex flex-col items-center gap-1 py-2 shrink-0 w-[48px]"
            style={{ background: 'var(--theme-sidebar-bg)' }}
          >
            <button
              title="Expand AI rail"
              aria-label="Expand AI rail"
              onClick={() => setRailCollapsed(false)}
              className="flex items-center justify-center w-8 h-8 rounded-md hover:bg-slate-200/50 dark:hover:bg-slate-800 transition-colors text-slate-500 dark:text-slate-400"
            >
              <Sparkles size={16} />
            </button>
            <button
              title="Problems"
              aria-label="Problems"
              onClick={() => onRailProblemsJump?.()}
              className="flex items-center justify-center w-8 h-8 rounded-md hover:bg-slate-200/50 dark:hover:bg-slate-800 transition-colors text-slate-500 dark:text-slate-400"
            >
              <Inbox size={16} />
            </button>
            <button
              title="Pipeline ribbon"
              aria-label="Pipeline ribbon"
              onClick={() => onRailRibbonJump?.()}
              className="flex items-center justify-center w-8 h-8 rounded-md hover:bg-slate-200/50 dark:hover:bg-slate-800 transition-colors text-slate-500 dark:text-slate-400"
            >
              <Layers size={16} />
            </button>
          </div>
        )}
        {sidePanel && !railCollapsed && (
          <>
            {/* Thin shell-rendered strip with the collapse chevron — AiSidePanel
                owns its own header and stays untouched (DO-NOT-EDIT). */}
            <div className="hidden lg:flex flex-col items-center w-6 shrink-0 border-l">
              <button
                title="Collapse AI rail"
                aria-label="Collapse AI rail"
                onClick={() => setRailCollapsed(true)}
                className="mt-2 flex items-center justify-center w-5 h-6 rounded-md hover:bg-slate-200/50 dark:hover:bg-slate-800 transition-colors text-slate-500 dark:text-slate-400"
              >
                <PanelRightClose size={14} />
              </button>
            </div>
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
          </>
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