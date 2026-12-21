// SPDX-License-Identifier: MPL-2.0
/**
 * ActivityBar — 48px vertical icon rail for the IDE Pro shell (campaign T1).
 *
 * Presentational and props-driven only: no fetching, no store access. All
 * colors come from the additive --theme-activity-* tokens declared in
 * styles/theme.css (light + dark blocks). Hosts own selection state and pass
 * it back down via `activeId` / `onSelect`.
 */
import React from 'react';

/** One activity-bar entry (icon + label; optional trailing badge). */
export interface ActivityBarItem {
  /** Stable id — also used for `data-testid="activity-item-<id>"`. */
  id: string;
  /** Icon node (e.g. a lucide-react element). */
  icon: React.ReactNode;
  /** Human-readable label — rendered as title/aria-label tooltip. */
  label: string;
  /** Optional trailing badge (counts, status dots). */
  badge?: React.ReactNode;
}

export interface ActivityBarProps {
  items: ActivityBarItem[];
  /** Currently selected item id (null = nothing selected). */
  activeId: string | null;
  /** Called with the item id when an entry is clicked. */
  onSelect: (id: string) => void;
}

const ActivityBar: React.FC<ActivityBarProps> = ({ items, activeId, onSelect }) => {
  return (
    <div
      data-testid="activity-bar"
      aria-label="IDE activity bar"
      className="hidden md:flex flex-col items-center gap-1 w-[48px] shrink-0 py-2 overflow-y-auto"
      style={{
        background: 'var(--theme-activity-bg)',
        borderRight: '1px solid var(--theme-activity-border)',
      }}
    >
      {items.map((item) => {
        const active = activeId === item.id;
        return (
          <button
            key={item.id}
            type="button"
            data-testid={`activity-item-${item.id}`}
            title={item.label}
            aria-label={item.label}
            aria-pressed={active}
            onClick={() => onSelect(item.id)}
            className="relative flex items-center justify-center w-9 h-9 rounded-md transition-colors hover:bg-[var(--theme-activity-hover)]"
            style={{
              background: active ? 'var(--theme-activity-hover)' : undefined,
              color: 'var(--theme-activity-fg)',
            }}
          >
            {item.icon}
            {item.badge != null && (
              <span
                data-testid={`activity-badge-${item.id}`}
                className="absolute top-0.5 right-0.5 min-w-[14px] px-0.5 rounded-full text-[9px] font-bold leading-[14px] text-center"
                style={{
                  background: 'var(--theme-activity-fg)',
                  color: 'var(--theme-activity-bg)',
                }}
              >
                {item.badge}
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
};

export default ActivityBar;
