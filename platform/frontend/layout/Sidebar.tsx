// SPDX-License-Identifier: MPL-2.0
import React, { useId } from 'react';
import { motion } from 'framer-motion';
import { EASE_OUT } from '../lib/motion';
import { useAppStore } from '../store/useAppStore';
import {
  NAV_ITEM_LABELS,
  SIDEBAR_ARIA_LABEL,
} from '../constants/navigation';
import { ChevronRight, ChevronLeft, LayoutDashboard, Wrench, Rocket, Workflow, Settings, LogOut, Radar, ClipboardCheck } from 'lucide-react';
import BrandMark from '../ui/BrandMark';

interface NavItemProps {
  icon: React.ReactNode;
  label: string;
  isActive?: boolean;
  isCollapsed?: boolean;
  onClick: () => void;
  className?: string;
  viewName?: string;
  indicatorId: string;
}

const NavItem: React.FC<NavItemProps> = ({
  icon,
  label,
  isActive = false,
  isCollapsed = false,
  onClick,
  className = '',
  viewName = '',
  indicatorId
}) => {
  const baseClasses = 'w-full flex items-center py-2.5 text-sm font-medium rounded-lg transition-colors text-left group relative focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary focus-visible:ring-offset-2';

  const stateClasses = isActive
    ? 'text-slate-900 dark:text-slate-50 bg-brand-primary-subtle font-semibold'
    : 'text-slate-600 dark:text-slate-400 hover:text-slate-950 dark:hover:text-slate-50 hover:bg-slate-50 dark:hover:bg-slate-700/50';

  return (
    <div className="relative">
      {isActive && (
        // UX-R10 — one shared indicator slides between items. `-mt-3` replaces
        // `-translate-y-1/2`: framer-motion writes an inline transform for the
        // layout animation, which would clobber a Tailwind translate class.
        <motion.div
          layoutId={indicatorId}
          initial={false}
          transition={{ duration: 0.2, ease: EASE_OUT }}
          data-testid="sidebar-active-indicator"
          aria-hidden="true"
          className="absolute left-0 top-1/2 -mt-3 h-6 w-[3px] bg-brand-primary rounded-r-[2px]"
        />
      )}
      <button
        onClick={onClick}
        data-testid={`sidebar-item-${viewName || 'btn'}`}
        className={`${baseClasses} ${stateClasses} ${isCollapsed ? 'justify-center px-0' : 'px-4'} ${className}`}
        title={isCollapsed ? label : undefined}
      >
        <span className={`w-6 h-6 flex-shrink-0 flex items-center justify-center ${isActive ? 'text-brand-primary' : 'text-slate-500 dark:text-slate-400 hover:text-slate-700 dark:hover:text-slate-300'}`}>
          {icon}
        </span>
        {!isCollapsed && <span className="ml-3 truncate">{label}</span>}
      </button>
    </div>
  );
};

interface SidebarProps {
  isSidebarCollapsed?: boolean;
  onToggleSidebar?: () => void;
}

const Sidebar: React.FC<SidebarProps> = ({ 
  isSidebarCollapsed = false, 
  onToggleSidebar 
}) => {
  const { currentView, navigate, signOut } = useAppStore();
  // UX-R10 — LayoutShell mounts TWO Sidbars (desktop + mobile drawer); a
  // global layoutId would make the hidden drawer's indicator fight the
  // visible one. useId scopes the shared-layout element per instance.
  const indicatorId = useId();

  return (
    <aside 
      data-testid="sidebar"
      aria-label={SIDEBAR_ARIA_LABEL}
      className={`hidden md:flex flex-col bg-white dark:bg-slate-900 border-r border-slate-200 dark:border-slate-700 transition-all duration-300 relative select-none h-screen ${
        isSidebarCollapsed ? 'w-20' : 'w-64'
      }`}
    >
      {/* Brand Header Logo */}
      <div className="flex items-center h-16 flex-shrink-0 px-4 bg-white dark:bg-slate-900 border-b border-slate-200 dark:border-slate-700 justify-between">
        <div className="flex items-center gap-2.5 overflow-hidden">
          <BrandMark
            size="md"
            withWordmark={!isSidebarCollapsed}
            wordmarkClassName="text-lg font-black tracking-tight animate-in fade-in duration-200"
          />
        </div>

        {/* Sidebar Collapse Toggle Button */}
        {onToggleSidebar && (
          <button
            onClick={onToggleSidebar}
            className="p-1 rounded bg-slate-50 dark:bg-slate-700 border border-slate-200 dark:border-slate-600 hover:bg-slate-100 dark:hover:bg-slate-600 text-slate-500 dark:text-slate-300 hover:text-slate-600 dark:hover:text-slate-300 transition min-h-[44px] min-w-[44px] lg:min-h-0 lg:min-w-0"
            aria-label={isSidebarCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
          >
            {isSidebarCollapsed ? <ChevronRight className="h-4 w-4" /> : <ChevronLeft className="h-4 w-4" />}
          </button>
        )}
      </div>

      {/* Main Nav Items Viewport */}
      <div className="flex-1 flex flex-col justify-between overflow-y-auto p-3">
        <div>
          {/* P2.1 — flat six-item IA: Dashboard, Generate, Runs, Deployments,
              Drift, Settings. Retired surfaces survive as redirects and
              Settings tabs, never as top-level nav entries. */}
          <nav className="space-y-1" data-testid="sidebar-nav">
            <NavItem viewName="dashboard" icon={<LayoutDashboard className="h-4 w-4" />} label={NAV_ITEM_LABELS.dashboard} isCollapsed={isSidebarCollapsed} isActive={currentView === 'dashboard'} indicatorId={indicatorId} onClick={() => navigate('dashboard')} />
            <NavItem viewName="generator" icon={<Wrench className="h-4 w-4" />} label={NAV_ITEM_LABELS.generator} isCollapsed={isSidebarCollapsed} isActive={currentView === 'generator'} indicatorId={indicatorId} onClick={() => navigate('generator')} />
            <NavItem viewName="pipeline-dashboard" icon={<Workflow className="h-4 w-4" />} label={NAV_ITEM_LABELS.runs} isCollapsed={isSidebarCollapsed} isActive={currentView === 'pipeline-dashboard'} indicatorId={indicatorId} onClick={() => navigate('pipeline-dashboard')} />
            <NavItem viewName="deployments" icon={<Rocket className="h-4 w-4" />} label={NAV_ITEM_LABELS.deployments} isCollapsed={isSidebarCollapsed} isActive={currentView === 'deployments'} indicatorId={indicatorId} onClick={() => navigate('deployments')} />
            {/* F2.8 — drift lane: what the fleet ACTUALLY looks like vs the code. */}
            <NavItem viewName="drift-inbox" icon={<Radar className="h-4 w-4" />} label={NAV_ITEM_LABELS.drift} isCollapsed={isSidebarCollapsed} isActive={currentView === 'drift-inbox'} indicatorId={indicatorId} onClick={() => navigate('drift-inbox')} />
            {/* T4 (kanban t_85105564) — the guarded remediation inbox: proposals
                awaiting review, directly after the drift lane that commissions them. */}
            <NavItem viewName="proposals-inbox" icon={<ClipboardCheck className="h-4 w-4" />} label={NAV_ITEM_LABELS.proposals} isCollapsed={isSidebarCollapsed} isActive={currentView === 'proposals-inbox'} indicatorId={indicatorId} onClick={() => navigate('proposals-inbox')} />
            {/* /settings/<tab> deep links map to this view via LocationSyncer,
                so the gear also highlights Billing/Developer/Audit/License/Team tabs. */}
            <NavItem viewName="settings" icon={<Settings className="h-4 w-4" />} label={NAV_ITEM_LABELS.settings} isCollapsed={isSidebarCollapsed} isActive={currentView === 'settings'} indicatorId={indicatorId} onClick={() => navigate('settings')} />
          </nav>
        </div>

        {/* Footer Actions */}
        <div className="mt-6 pt-4 border-t border-slate-200 dark:border-slate-700">
          <nav className="space-y-1">
            <NavItem
              viewName="signout"
              icon={<LogOut className="h-4 w-4" />}
              label="Sign Out"
              isCollapsed={isSidebarCollapsed}
              onClick={signOut}
              className="text-red-500 hover:text-red-600 dark:hover:bg-red-950/30 hover:bg-red-50"
              indicatorId={indicatorId}
            />
          </nav>
        </div>
      </div>
    </aside>
  );
};

export default Sidebar;
