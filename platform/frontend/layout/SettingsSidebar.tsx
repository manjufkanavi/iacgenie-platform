// SPDX-License-Identifier: MPL-2.0
/**
 * UX redesign — two-level collapsible vertical navigation for the settings
 * page (>=768px). Restraint over decoration: hierarchy comes from weight,
 * size and spacing; one accent (brand orange) marks the active tab and the
 * group headers that contain it.
 *
 * Two collapse mechanisms, both persisted to localStorage:
 *  1. Per-group disclosure headers (auto-expanded when you navigate INTO a
 *     collapsed group; manual collapse of the ACTIVE group is respected).
 *  2. A full icon rail (`railCollapsed`, owned by SettingsPage) for users who
 *     want maximum content width — flat list in SETTINGS_TAB_IDS order with
 *     hairline separators carrying the grouping, hover/focus tooltips.
 *
 * Contract preserved:
 *  - container keeps data-testid="settings-nav-tabs" + role="tablist";
 *  - every item button keeps data-testid="settings-nav-<id>", role="tab",
 *    aria-selected and ArrowLeft/ArrowRight cycling over the FULL ordered
 *    SETTINGS_TAB_IDS list (grouping is presentation only);
 *  - the LAST tab in the DOM stays "advanced".
 */
import React, { useEffect, useState } from 'react';
import { ChevronRight, ChevronsLeft, ChevronsRight } from 'lucide-react';
import { SETTINGS_GROUPS, SETTINGS_TAB_IDS } from '../settings/settingsTabs';
import { getSettingsNavItem } from './settingsNavItems';

interface SettingsSidebarProps {
  activeTab: string;
  onSelect: (tab: string) => void;
  /** Icon-rail mode — owned by SettingsPage (persisted there). */
  railCollapsed: boolean;
  onToggleRail: () => void;
}

const COLLAPSED_GROUPS_KEY = 'iacgenie.settings.collapsedGroups';

/** Lazy read — default EMPTY SET means everything starts expanded. */
function readCollapsedGroups(): Set<string> {
  if (typeof window === 'undefined') return new Set();
  try {
    const raw = window.localStorage.getItem(COLLAPSED_GROUPS_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return new Set(parsed.filter((v): v is string => typeof v === 'string'));
    }
  } catch {
    // Corrupt storage → fall back to the all-expanded default.
  }
  return new Set();
}

const SettingsSidebar: React.FC<SettingsSidebarProps> = ({ activeTab, onSelect, railCollapsed, onToggleRail }) => {
  const [collapsed, setCollapsed] = useState<Set<string>>(readCollapsedGroups);

  // Persist collapse state (effect write, mirrors layout/TopBar.tsx pattern).
  useEffect(() => {
    if (typeof window === 'undefined') return;
    window.localStorage.setItem(COLLAPSED_GROUPS_KEY, JSON.stringify([...collapsed]));
  }, [collapsed]);

  // AUTO-EXPAND RULE: getAllByRole('tab') drops aria-hidden subtrees, so the
  // group owning the active tab must never stay hidden. Deps are [activeTab]
  // ONLY — manual collapse of the ACTIVE group is respected and persists (the
  // header locator dot keeps the location visible).
  useEffect(() => {
    setCollapsed(prev => {
      const g = SETTINGS_GROUPS.find(g => (g.tabs as readonly string[]).includes(activeTab));
      if (!g || !prev.has(g.id)) return prev;
      const next = new Set(prev);
      next.delete(g.id);
      return next;
    });
  }, [activeTab]);

  const toggleGroup = (groupId: string) => {
    setCollapsed(prev => {
      const next = new Set(prev);
      if (next.has(groupId)) next.delete(groupId);
      else next.add(groupId);
      return next;
    });
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>, tabId: string) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    const ids = SETTINGS_TAB_IDS as readonly string[];
    const currentIndex = ids.indexOf(tabId);
    const nextIndex =
      event.key === 'ArrowRight'
        ? (currentIndex + 1) % ids.length
        : (currentIndex - 1 + ids.length) % ids.length;
    onSelect(ids[nextIndex]);
  };

  const groupOf = (tabId: string) =>
    SETTINGS_GROUPS.find(g => (g.tabs as readonly string[]).includes(tabId));

  const renderItem = (tabId: string, tabIndex?: number) => {
    const item = getSettingsNavItem(tabId);
    if (!item) return null;
    const isActive = activeTab === tabId;
    return (
      <button
        key={tabId}
        type="button"
        role="tab"
        aria-selected={isActive}
        aria-controls="settings-tab-panel"
        tabIndex={tabIndex}
        onClick={() => onSelect(tabId)}
        onKeyDown={(event) => handleKeyDown(event, tabId)}
        data-testid={`settings-nav-${item.id}`}
        className={`relative flex w-full items-center gap-2.5 h-11 px-3 rounded-lg text-left
                    transition-colors duration-150 ease-out
                    focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand-primary/60
                    ${isActive
                      ? 'bg-brand-primary-subtle text-brand-primary font-semibold'
                      : 'text-slate-600 dark:text-slate-400 font-medium hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-700/50'}`}
      >
        {isActive && (
          <span className="absolute left-0 top-1/2 h-5 w-[3px] -translate-y-1/2 rounded-full bg-brand-primary" aria-hidden="true" />
        )}
        <span className="w-5 h-5 flex items-center justify-center shrink-0" aria-hidden="true">{item.icon}</span>
        <span className="truncate">{item.label}</span>
      </button>
    );
  };

  const renderRailItem = (tabId: string) => {
    const item = getSettingsNavItem(tabId);
    if (!item) return null;
    const isActive = activeTab === tabId;
    return (
      <button
        key={tabId}
        type="button"
        data-testid={`settings-nav-${item.id}`}
        role="tab"
        aria-selected={isActive}
        aria-controls="settings-tab-panel"
        aria-label={item.label}
        onClick={() => onSelect(tabId)}
        onKeyDown={(event) => handleKeyDown(event, tabId)}
        className={`group relative mx-auto flex h-11 w-11 items-center justify-center rounded-lg
                    transition-colors duration-150 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand-primary/60
                    ${isActive
                      ? 'bg-brand-primary-subtle text-brand-primary'
                      : 'text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700/50 hover:text-slate-900 dark:hover:text-slate-200'}`}
      >
        <span className="w-5 h-5 flex items-center justify-center" aria-hidden="true">{item.icon}</span>
        <span
          aria-hidden="true"
          className="pointer-events-none absolute left-full top-1/2 ml-2 z-50 -translate-y-1/2 whitespace-nowrap
                     rounded-md bg-slate-900 px-2 py-1 text-xs font-medium text-white shadow-md
                     opacity-0 transition-opacity duration-150 group-hover:opacity-100 group-focus-within:opacity-100
                     dark:bg-slate-700"
        >
          {item.label}
        </span>
      </button>
    );
  };

  if (railCollapsed) {
    // Flat icon list in SETTINGS_TAB_IDS order; hairline separators carry the
    // grouping. DOM order preserved → last tab in the DOM stays "advanced".
    let previousGroupId: string | undefined;
    return (
      <aside className={`shrink-0 transition-[width] duration-200 ease-out ${railCollapsed ? 'w-16' : 'w-[240px]'}`}>
        <nav
          className="sticky top-6 max-h-[calc(100vh-3rem)] overflow-y-auto bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-2xl p-1.5 shadow-sm"
          data-testid="settings-nav-tabs"
          role="tablist"
          aria-label="Settings sections"
        >
          <button
            type="button"
            onClick={onToggleRail}
            aria-label="Expand sidebar"
            className="mx-auto mb-2 flex h-11 w-11 items-center justify-center rounded-lg text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700/50 hover:text-slate-900 dark:hover:text-slate-200 transition-colors duration-150 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand-primary/60"
          >
            <ChevronsRight className="h-5 w-5" aria-hidden="true" />
          </button>
          {(SETTINGS_TAB_IDS as readonly string[]).map((tabId) => {
            const groupId = groupOf(tabId)?.id;
            const separator = previousGroupId !== undefined && groupId !== undefined && groupId !== previousGroupId;
            previousGroupId = groupId ?? previousGroupId;
            return (
              <React.Fragment key={tabId}>
                {separator && (
                  <div className="border-t border-slate-200 dark:border-slate-700 my-2 mx-4" aria-hidden="true" />
                )}
                {renderRailItem(tabId)}
              </React.Fragment>
            );
          })}
        </nav>
      </aside>
    );
  }

  return (
    <aside className="w-[240px] shrink-0 transition-[width] duration-200 ease-out">
      <nav
        className="sticky top-6 max-h-[calc(100vh-3rem)] overflow-y-auto bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-2xl p-2 shadow-sm"
        data-testid="settings-nav-tabs"
        role="tablist"
        aria-label="Settings sections"
      >
        <button
          type="button"
          onClick={onToggleRail}
          aria-label="Collapse sidebar"
          className="mb-2 flex h-9 w-full items-center justify-center gap-2 rounded-lg px-3 text-xs font-medium text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700/50 hover:text-slate-900 dark:hover:text-slate-200 transition-colors duration-150 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand-primary/60"
        >
          <ChevronsLeft className="h-4 w-4" aria-hidden="true" /> Collapse
        </button>
        {SETTINGS_GROUPS.map((group) => {
          const isCollapsed = collapsed.has(group.id);
          return (
            <div key={group.id}>
              <button
                type="button"
                id={`settings-group-header-${group.id}`}
                aria-expanded={!isCollapsed}
                aria-controls={`settings-group-${group.id}`}
                onClick={() => toggleGroup(group.id)}
                className="sticky top-0 z-10 flex w-full items-center justify-between gap-2
                           rounded-md px-3 h-8 text-xs font-semibold tracking-normal
                           text-slate-500 dark:text-slate-400
                           hover:text-slate-700 dark:hover:text-slate-200
                           hover:bg-slate-50 dark:hover:bg-slate-700/40
                           focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand-primary/60
                           transition-colors duration-150 ease-out"
              >
                <span className="flex items-center gap-1.5 truncate">
                  {group.label}
                  {(group.tabs as readonly string[]).includes(activeTab) && (
                    <span className="h-1.5 w-1.5 rounded-full bg-brand-primary" aria-hidden="true" />
                  )}
                </span>
                <ChevronRight
                  className={`h-3.5 w-3.5 shrink-0 text-slate-400 transition-transform duration-150 ${isCollapsed ? '' : 'rotate-90'}`}
                  aria-hidden="true"
                />
              </button>
              <div
                id={`settings-group-${group.id}`}
                role="group"
                aria-labelledby={`settings-group-header-${group.id}`}
                aria-hidden={isCollapsed ? true : undefined}
              >
                <div
                  className={`overflow-hidden transition-[max-height,opacity] duration-200 ease-out
                              ${isCollapsed ? 'max-h-0 opacity-0' : 'max-h-[240px] opacity-100'}`}
                >
                  <div className="space-y-1 pt-1 pb-1">
                    {group.tabs.map((tabId) => renderItem(tabId, isCollapsed ? -1 : undefined))}
                  </div>
                </div>
              </div>
            </div>
          );
        })}
      </nav>
    </aside>
  );
};

export default SettingsSidebar;
export type { SettingsSidebarProps };
