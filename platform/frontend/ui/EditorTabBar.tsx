// SPDX-License-Identifier: MPL-2.0
/**
 * EditorTabBar — file tabs for the IDE workspace (T1 chrome skeleton).
 *
 * Repurposed from the GenerativePreviewPane chrome pattern: horizontal tab
 * strip with active indicator, dirty dot, close button, and keyboard nav.
 * All colors via --theme-* tokens for dark/light coherence.
 */
import React from 'react';
import { X } from 'lucide-react';

export interface EditorTabItem {
  id: string;
  name: string;
  isActive: boolean;
  isDirty?: boolean;
}

export interface EditorTabBarProps {
  tabs: EditorTabItem[];
  onTabClick: (tab: EditorTabItem) => void;
  onTabClose?: (tab: EditorTabItem) => void;
  /** Additional className. */
  className?: string;
}

const EditorTabBar: React.FC<EditorTabBarProps> = ({
  tabs,
  onTabClick,
  onTabClose,
  className = '',
}) => {
  const handleKeyDown = (
    e: React.KeyboardEvent<HTMLDivElement>,
    tab: EditorTabItem,
    index: number,
  ) => {
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      const next = tabs[index + 1];
      if (next) onTabClick(next);
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      const prev = tabs[index - 1];
      if (prev) onTabClick(prev);
    } else if ((e.key === 'Enter' || e.key === ' ') && !tab.isActive) {
      e.preventDefault();
      onTabClick(tab);
    }
  };

  return (
    <div
      className={`flex items-center h-9 min-h-[36px] shrink-0 overflow-x-auto scrollbar-none ${className}`}
      style={{
        background: 'var(--theme-topbar-bg)',
        borderBottom: '1px solid var(--theme-tab-active-border)',
      }}
      role="tablist"
      aria-label="Editor file tabs"
      data-testid="editor-tab-bar"
    >
      {tabs.map((tab, idx) => (
        <div
          key={tab.id}
          role="tab"
          aria-selected={tab.isActive}
          aria-label={`File: ${tab.name}`}
          tabIndex={tab.isActive ? 0 : -1}
          className={`
            relative flex items-center gap-1.5 px-3 h-full cursor-pointer select-none
            transition-colors duration-100 max-w-[180px] min-w-[72px] border-r
          `}
          style={{
            background: tab.isActive
              ? 'var(--theme-tab-active-bg)'
              : 'var(--theme-tab-inactive-bg)',
            color: tab.isActive
              ? 'var(--theme-tx)'
              : 'var(--theme-tab-inactive-text)',
            borderColor: 'var(--theme-dock-border)',
          }}
          onClick={() => onTabClick(tab)}
          onKeyDown={(e) => handleKeyDown(e, tab, idx)}
          onMouseEnter={(e) => {
            if (!tab.isActive) {
              (e.currentTarget as HTMLDivElement).style.background =
                'var(--theme-tab-hover-bg)';
            }
          }}
          onMouseLeave={(e) => {
            if (!tab.isActive) {
              (e.currentTarget as HTMLDivElement).style.background =
                'var(--theme-tab-inactive-bg)';
            }
          }}
        >
          {/* File type icon placeholder */}
          <span className="shrink-0 text-[10px] font-bold opacity-60">
            {tab.name.endsWith('.tf') || tab.name.endsWith('.tfvars')
              ? 'TF'
              : tab.name.endsWith('.json')
                ? '{ }'
                : '⌥'}
          </span>

          {/* Tab label */}
          <span className="truncate text-xs font-medium">{tab.name}</span>

          {/* Dirty indicator */}
          {tab.isDirty && (
            <span
              className="shrink-0 rounded-full"
              style={{
                width: '6px',
                height: '6px',
                background: 'var(--theme-tab-dirty)',
              }}
              aria-label="Unsaved changes"
            />
          )}

          {/* Close button */}
          {onTabClose && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onTabClose(tab);
              }}
              className="shrink-0 p-0.5 rounded opacity-50 hover:opacity-100 transition-opacity"
              aria-label={`Close ${tab.name}`}
            >
              <X size={11} />
            </button>
          )}

          {/* Active tab bottom accent */}
          {tab.isActive && (
            <div
              className="absolute bottom-0 left-0 right-0 h-[2px]"
              style={{ background: 'var(--theme-tab-active-border)' }}
            />
          )}
        </div>
      ))}
    </div>
  );
};

export default EditorTabBar;