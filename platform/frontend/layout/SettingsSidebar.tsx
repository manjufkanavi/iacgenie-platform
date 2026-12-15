// SPDX-License-Identifier: MPL-2.0
/**
 * UX overhaul — grouped vertical navigation for the settings page (≥768px).
 *
 * The flat 15-pill strip is replaced (at desktop widths) by a sticky, grouped
 * sidebar driven by SETTINGS_GROUPS: project config, AI surfaces, federation
 * and destructive actions are no longer undifferentiated peers.
 *
 * Contract preserved:
 *  - container keeps data-testid="settings-nav-tabs" + role="tablist";
 *  - every item button keeps data-testid="settings-nav-<id>", role="tab",
 *    aria-selected and ArrowLeft/ArrowRight cycling over the FULL ordered
 *    SETTINGS_TAB_IDS list (grouping is presentation only);
 *  - active styling is FLAT (no gradients): subtle brand fill + border.
 */
import React from 'react';
import { SETTINGS_GROUPS, SETTINGS_TAB_IDS } from '../settings/settingsTabs';
import { getSettingsNavItem } from './settingsNavItems';

interface SettingsSidebarProps {
  activeTab: string;
  onSelect: (tab: string) => void;
}

const ACTIVE_ITEM_CLASSES =
  'bg-brand-primary-subtle text-brand-primary border border-brand-primary-border font-semibold';
const IDLE_ITEM_CLASSES =
  'border border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700/50';

const SettingsSidebar: React.FC<SettingsSidebarProps> = ({ activeTab, onSelect }) => {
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

  return (
    <aside className="w-[224px] shrink-0">
      <nav
        className="sticky top-6 max-h-[calc(100vh-3rem)] overflow-y-auto bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-600 rounded-2xl p-2 space-y-4"
        data-testid="settings-nav-tabs"
        role="tablist"
        aria-label="Settings sections"
      >
        {SETTINGS_GROUPS.map((group) => (
          <div key={group.id}>
            <div className="px-3 pb-1.5 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
              {group.label}
            </div>
            <div className="space-y-1">
              {group.tabs.map((tabId) => {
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
                    onClick={() => onSelect(tabId)}
                    onKeyDown={(event) => handleKeyDown(event, tabId)}
                    className={`w-full flex items-center gap-2.5 px-3 py-2 text-sm rounded-xl transition-colors text-left ${
                      isActive ? ACTIVE_ITEM_CLASSES : IDLE_ITEM_CLASSES
                    }`}
                    data-testid={`settings-nav-${item.id}`}
                  >
                    <span className="w-5 h-5 flex items-center justify-center shrink-0" aria-hidden="true">
                      {item.icon}
                    </span>
                    <span className="truncate">{item.label}</span>
                  </button>
                );
              })}
            </div>
          </div>
        ))}
      </nav>
    </aside>
  );
};

export default SettingsSidebar;
