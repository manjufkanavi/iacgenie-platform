// SPDX-License-Identifier: MPL-2.0
/**
 * BottomDock — resizable bottom panel for the IDE workspace (T1 chrome skeleton,
 * extended in T3 with a panes registry).
 *
 * Features:
 *   - Drag handle at top edge for resize (pointer events).
 *   - Default height 264px, minimum 120px.
 *   - Collapsible (double-click handle or chevron button).
 *   - All colors via --theme-* tokens.
 *   - T3: `panes` registry (Pipeline | Problems | Logs | Plan | Apply …) with
 *     keep-alive rendering — every registered pane body stays mounted, the
 *     inactive ones hidden via display:none, so stage timers, mount probes and
 *     event handlers keep parity across tab switches. The legacy
 *     tabs/activeTab/onTabChange/children API is untouched for IdeWorkspaceShell
 *     and its consumers (falls back whenever `panes` is absent).
 */
import React, { useState, useCallback, useRef, useEffect } from 'react';
import { ChevronDown, ChevronUp } from 'lucide-react';

/** One registered dock pane (T3 panes registry). */
export interface DockPane {
  /** Stable id — also used for `data-testid="dock-pane-tab-<id>"`. */
  id: string;
  /** Tab-bar label. */
  label: string;
  /** Optional trailing badge (counts, status dots). */
  badge?: React.ReactNode;
  /** Pane body — kept mounted (keep-alive) while the dock is expanded. */
  content: React.ReactNode;
}

export interface BottomDockProps {
  /** Content rendered inside the dock body (legacy single-child API). */
  children?: React.ReactNode;
  /** Tab labels for the dock header (e.g. ['Terminal', 'Output', 'Problems']). */
  tabs?: string[];
  /** Index of the active tab. */
  activeTab?: number;
  /** Callback when a tab is clicked. */
  onTabChange?: (index: number) => void;
  /** Whether the dock starts collapsed. */
  defaultCollapsed?: boolean;
  /** Additional className. */
  className?: string;
  /** T3: pane registry. When present it REPLACES the legacy tabs/children API. */
  panes?: DockPane[];
  /** T3: controlled active pane id (defaults to the first pane). */
  activePaneId?: string;
  /** T3: fired when a pane tab is clicked. */
  onPaneChange?: (id: string) => void;
}

const DOCK_DEFAULT_HEIGHT = 264;
const DOCK_MIN_HEIGHT = 120;
const DOCK_MAX_HEIGHT = 600;

/**
 * Pure auto-switch resolver (T3): which pane SHOULD the dock take over when a
 * noteworthy transition lands? running/failed → 'logs'; a freshly loaded plan →
 * 'plan'; nothing pressing → null (the caller keeps whatever pane is open).
 * Exported so panels can drive one-shot transition effects with it.
 */
export function resolveDefaultPaneId({
  isExecuting,
  hasFailed,
  planReady,
}: {
  isExecuting: boolean;
  hasFailed: boolean;
  planReady: boolean;
}): 'logs' | 'plan' | null {
  if (isExecuting) return 'logs';
  if (hasFailed) return 'logs';
  if (planReady) return 'plan';
  return null;
}

const BottomDock: React.FC<BottomDockProps> = ({
  children,
  tabs = ['Terminal', 'Output'],
  activeTab = 0,
  onTabChange,
  defaultCollapsed = false,
  className = '',
  panes,
  activePaneId,
  onPaneChange,
}) => {
  const [height, setHeight] = useState(defaultCollapsed ? 0 : DOCK_DEFAULT_HEIGHT);
  const [collapsed, setCollapsed] = useState(defaultCollapsed);
  const [isDragging, setIsDragging] = useState(false);
  const dragStartY = useRef(0);
  const startHeight = useRef(DOCK_DEFAULT_HEIGHT);
  const containerRef = useRef<HTMLDivElement>(null);

  const usePanes = Array.isArray(panes) && panes.length > 0;
  const effectivePaneId = usePanes
    ? activePaneId ?? panes![0].id
    : undefined;

  const handlePointerDown = useCallback(
    (e: React.PointerEvent) => {
      if (collapsed) return;
      e.preventDefault();
      setIsDragging(true);
      dragStartY.current = e.clientY;
      startHeight.current = height;
      (e.target as HTMLElement).setPointerCapture(e.pointerId);
    },
    [collapsed, height],
  );

  const handlePointerMove = useCallback(
    (e: React.PointerEvent) => {
      if (!isDragging) return;
      const delta = dragStartY.current - e.clientY;
      const newHeight = Math.min(
        DOCK_MAX_HEIGHT,
        Math.max(DOCK_MIN_HEIGHT, startHeight.current + delta),
      );
      setHeight(newHeight);
    },
    [isDragging],
  );

  const handlePointerUp = useCallback((e: React.PointerEvent) => {
    setIsDragging(false);
    (e.target as HTMLElement).releasePointerCapture(e.pointerId);
  }, []);

  const toggleCollapsed = useCallback(() => {
    setCollapsed((prev) => {
      if (!prev) {
        // Collapsing: store current height, set to 0
        return true;
      }
      // Expanding: restore default
      setHeight(DOCK_DEFAULT_HEIGHT);
      return false;
    });
  }, []);

  const handleDoubleClick = useCallback(() => {
    toggleCollapsed();
  }, [toggleCollapsed]);

  // Keyboard accessibility for the drag handle
  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (e.key === 'ArrowUp' && !collapsed) {
        e.preventDefault();
        setHeight((h) => Math.min(DOCK_MAX_HEIGHT, h + 20));
      } else if (e.key === 'ArrowDown' && !collapsed) {
        e.preventDefault();
        setHeight((h) => Math.max(DOCK_MIN_HEIGHT, h - 20));
      } else if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        toggleCollapsed();
      }
    },
    [collapsed, toggleCollapsed],
  );

  useEffect(() => {
    if (!isDragging) return;
    const handleGlobalUp = () => setIsDragging(false);
    window.addEventListener('pointerup', handleGlobalUp);
    return () => window.removeEventListener('pointerup', handleGlobalUp);
  }, [isDragging]);

  const effectiveHeight = collapsed ? 0 : height;

  return (
    <div
      ref={containerRef}
      className={`flex flex-col shrink-0 ${className}`}
      style={{
        height: `${effectiveHeight}px`,
        background: 'var(--theme-dock-bg)',
        borderTop: '1px solid var(--theme-dock-border)',
        transition: isDragging ? 'none' : 'height 150ms ease',
      }}
      data-testid="ide-bottom-dock"
      aria-label="Bottom dock panel"
    >
      {/* Drag handle */}
      <div
        role="separator"
        aria-orientation="horizontal"
        aria-label="Resize bottom dock"
        aria-valuenow={effectiveHeight}
        aria-valuemin={DOCK_MIN_HEIGHT}
        aria-valuemax={DOCK_MAX_HEIGHT}
        tabIndex={0}
        className="group flex items-center justify-center h-3 shrink-0 cursor-row-resize select-none"
        style={{ borderBottom: '1px solid var(--theme-dock-border)' }}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onDoubleClick={handleDoubleClick}
        onKeyDown={handleKeyDown}
      >
        <div
          className="w-8 h-1 rounded-full transition-colors"
          style={{
            background: isDragging
              ? 'var(--theme-dock-handle-hover)'
              : 'var(--theme-dock-handle)',
          }}
        />
      </div>

      {/* Dock header with tabs + collapse toggle */}
      {!collapsed && (
        <div
          className="flex items-center gap-1 px-3 h-8 shrink-0"
          style={{ borderBottom: '1px solid var(--theme-dock-border)' }}
        >
          {usePanes
            ? panes!.map((pane) => {
                const active = pane.id === effectivePaneId;
                return (
                  <button
                    key={pane.id}
                    type="button"
                    data-testid={`dock-pane-tab-${pane.id}`}
                    className={`px-2 py-0.5 text-[11px] font-semibold rounded transition-colors inline-flex items-center gap-1 ${
                      active
                        ? 'text-[var(--theme-ai)]'
                        : 'text-[var(--theme-statusbar-text)] hover:text-[var(--theme-tx)]'
                    }`}
                    style={
                      active
                        ? { background: 'var(--theme-ai-soft)' }
                        : undefined
                    }
                    onClick={() => onPaneChange?.(pane.id)}
                    aria-pressed={active}
                  >
                    {pane.label}
                    {pane.badge != null && (
                      <span
                        className="px-1 rounded-full text-[10px] font-bold bg-[var(--theme-dock-handle)] text-[var(--theme-tx)]"
                        data-testid={`dock-pane-badge-${pane.id}`}
                      >
                        {pane.badge}
                      </span>
                    )}
                  </button>
                );
              })
            : tabs.map((tab, idx) => (
                <button
                  key={tab}
                  type="button"
                  className={`px-2 py-0.5 text-[11px] font-semibold rounded transition-colors ${
                    idx === activeTab
                      ? 'text-[var(--theme-ai)]'
                      : 'text-[var(--theme-statusbar-text)] hover:text-[var(--theme-tx)]'
                  }`}
                  style={
                    idx === activeTab
                      ? { background: 'var(--theme-ai-soft)' }
                      : undefined
                  }
                  onClick={() => onTabChange?.(idx)}
                  aria-pressed={idx === activeTab}
                >
                  {tab}
                </button>
              ))}
          <div className="flex-1" />
          <button
            type="button"
            className="p-1 rounded opacity-60 hover:opacity-100 transition-opacity"
            onClick={toggleCollapsed}
            aria-label={collapsed ? 'Expand dock' : 'Collapse dock'}
          >
            {collapsed ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
          </button>
        </div>
      )}

      {/* Dock body — panes registry (keep-alive) OR legacy single child */}
      {!collapsed && usePanes && (
        <div className="flex-1 min-h-0 min-w-0">
          {panes!.map((pane) => {
            const active = pane.id === effectivePaneId;
            return (
              <div
                key={pane.id}
                role="tabpanel"
                aria-label={pane.label}
                aria-hidden={!active}
                data-testid={`dock-pane-${pane.id}`}
                className={active ? 'h-full overflow-auto p-3' : undefined}
                style={active ? undefined : { display: 'none' }}
              >
                {pane.content}
              </div>
            );
          })}
        </div>
      )}
      {!collapsed && !usePanes && children && (
        <div className="flex-1 min-h-0 overflow-auto p-3">
          {children}
        </div>
      )}

      {/* Collapsed state: show expand button only */}
      {collapsed && (
        <div className="flex items-center justify-center h-full">
          <button
            type="button"
            className="p-1 rounded opacity-60 hover:opacity-100 transition-opacity"
            onClick={toggleCollapsed}
            aria-label="Expand dock"
          >
            <ChevronUp size={14} />
          </button>
        </div>
      )}
    </div>
  );
};

export default BottomDock;
