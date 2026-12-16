// SPDX-License-Identifier: MPL-2.0
import React from 'react';
import { useAppStore } from '../store/useAppStore';
import { View } from '../types';
import { MOBILE_NAV_ARIA_LABEL, MOBILE_NAV_ITEM_LABELS } from '../constants/navigation';
import { LayoutDashboard, Terminal, RefreshCw, Radar, Settings, ClipboardCheck } from 'lucide-react';

/**
 * Phone bottom bar (EVOLUTION-PLAN §5 U1.13).
 *
 *  - labels come from `constants/navigation` — the SAME glossary the desktop
 *    sidebar reads ("Runs", never "Workflows"; "Usage Analytics", never
 *    "Analytics");
 *  - every target clears 44px on phones and relaxes back to desktop density;
 *  - `padding-bottom` honours the iPhone home indicator via safe-area insets.
 */
const MobileNav: React.FC = () => {
  const { currentView, navigate } = useAppStore();

  const navItems: { id: keyof typeof MOBILE_NAV_ITEM_LABELS; label: string; view: View; icon: React.ComponentType<any> }[] = [
    { id: 'dashboard', label: MOBILE_NAV_ITEM_LABELS.dashboard, view: 'dashboard', icon: LayoutDashboard },
    { id: 'generator', label: MOBILE_NAV_ITEM_LABELS.generator, view: 'generator', icon: Terminal },
    { id: 'runs', label: MOBILE_NAV_ITEM_LABELS.runs, view: 'pipeline-dashboard', icon: RefreshCw },
    { id: 'drift', label: MOBILE_NAV_ITEM_LABELS.drift, view: 'drift-inbox', icon: Radar },
    { id: 'proposals', label: MOBILE_NAV_ITEM_LABELS.proposals, view: 'proposals-inbox', icon: ClipboardCheck },
    { id: 'settings', label: MOBILE_NAV_ITEM_LABELS.settings, view: 'settings', icon: Settings },
  ];

  return (
    <nav
      className="md:hidden fixed bottom-0 left-0 right-0 min-h-[64px] pb-[env(safe-area-inset-bottom)] bg-white/95 dark:bg-slate-900/95 backdrop-blur-md border-t border-slate-200 dark:border-slate-700 z-40 flex items-stretch justify-around px-2 pt-1 shadow-lg"
      aria-label={MOBILE_NAV_ARIA_LABEL}
    >
      {navItems.map((item) => {
        const Icon = item.icon;
        const isActive = currentView === item.view ||
                         (item.view === 'pipeline-dashboard' && currentView.startsWith('pipeline')) ||
                         (item.view === 'settings' && ['settings', 'team-members', 'integration-hub', 'cloud-credentials', 'billing', 'developer', 'audit-log'].includes(currentView));

        return (
          <button
            key={item.id}
            type="button"
            onClick={() => navigate(item.view)}
            aria-current={isActive ? 'page' : undefined}
            data-testid={`mobile-nav-${item.id}`}
            className={`flex min-h-[44px] flex-1 flex-col items-center justify-center py-1.5 transition-colors relative ${
              isActive ? 'text-brand-primary dark:text-brand-primary font-bold' : 'text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200'
            }`}
          >
            {isActive && (
              <span className="absolute top-0 h-0.5 w-8 bg-brand-primary rounded-full" aria-hidden="true" />
            )}
            <Icon className="h-5 w-5" aria-hidden="true" />
            <span className="mt-1 max-w-[76px] text-center text-xs leading-tight tracking-tight">
              {item.label}
            </span>
          </button>
        );
      })}
    </nav>
  );
};

export default MobileNav;
