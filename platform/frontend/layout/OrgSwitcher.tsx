// SPDX-License-Identifier: MPL-2.0
/**
 * OrgSwitcher — which TENANT am I working in? (EVOLUTION-PLAN §F8.6)
 *
 * Mounted exactly ONCE, in `layout/TopBar.tsx`, beside `<ProjectDropdown/>`.
 * That placement is deliberate: U0.7 taught us that a piece of chrome rebuilt
 * for the mobile bar and again for the desktop bar drifts apart within a week,
 * so there is one component, one store slice, one place to change.
 *
 * STATE LIVES IN `useAppStore` (orgs / currentOrg / setCurrentOrgId / listOrgs)
 * mirroring the projects triple — no second store, no local copy of the roster.
 * Selecting an org persists through the store (localStorage `currentOrgId`),
 * which is what every org-scoped screen (members, invitations, overrides) keys
 * off.
 *
 * HONEST STATES (§U0.4)
 * ---------------------
 * A failed roster load is SHOWN, not swallowed: the panel repeats the store's
 * `orgError` and offers a retry, because a switcher that silently lists nothing
 * reads as "you have no organizations" — a lie with consequences. While the
 * fetch is in flight the trigger is disabled rather than clickable-into-nothing.
 */

import React, { useEffect, useRef, useState } from 'react';
import { Building2, ChevronDown, RotateCw } from 'lucide-react';
import { motion } from 'framer-motion';
import { EASE_OUT } from '../lib/motion';

import { roleLabel } from '../constants/roles';
import { useAppStore } from '../store/useAppStore';

const OrgSwitcher: React.FC = () => {
  const { orgs, currentOrg, setCurrentOrgId, listOrgs, isLoadingOrgs, orgError } = useAppStore();
  const [isOpen, setIsOpen] = useState(false);
  const dropdownRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    listOrgs();
    // Mount-only on purpose: the roster is refreshed by the store, not by re-render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(event.target as Node)) {
        setIsOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  const handleSelect = async (orgId: string) => {
    try {
      await setCurrentOrgId(orgId);
      setIsOpen(false);
    } catch (err) {
      console.error(err);
    }
  };

  return (
    <div className="relative" ref={dropdownRef} data-testid="org-switcher">
      <button
        onClick={() => setIsOpen(!isOpen)}
        disabled={isLoadingOrgs}
        data-testid="top-bar-org-switcher"
        aria-haspopup="menu"
        aria-expanded={isOpen}
        aria-label="Switch organization"
        className="flex items-center gap-2 px-3 py-1.5 rounded-lg border border-transparent hover:border-slate-300 dark:hover:border-slate-500 hover:bg-gray-50 dark:hover:bg-slate-700 transition-all text-sm font-medium text-gray-700 dark:text-slate-200 bg-white dark:bg-slate-900 disabled:opacity-60 disabled:cursor-not-allowed max-md:min-h-[44px]"
      >
        <Building2 className="h-4 w-4 text-brand-primary" />
        <span className="max-w-[150px] truncate">{currentOrg?.name || 'Select Organization'}</span>
        <ChevronDown className={`h-4 w-4 text-gray-400 dark:text-slate-500 transition-transform ${isOpen ? 'rotate-180' : ''}`} />
      </button>

      {isOpen && (
        <motion.div
          initial={{ opacity: 0, scale: 0.96 }}
          animate={{ opacity: 1, scale: 1 }}
          transition={{ duration: 0.15, ease: EASE_OUT }}
          style={{ transformOrigin: 'top left' }}
          className="absolute left-0 mt-2 w-64 rounded-xl border border-gray-150 dark:border-slate-700 bg-white dark:bg-slate-800 shadow-xl z-55 overflow-hidden py-1"
          role="menu"
          data-testid="org-switcher-menu"
        >
          <div className="px-3 py-2 text-xs font-semibold text-gray-400 dark:text-slate-500 border-b border-gray-100 dark:border-slate-700">
            Organizations
          </div>

          {isLoadingOrgs && (
            <div className="px-4 py-3 text-xs text-gray-400 dark:text-slate-500" data-testid="org-switcher-loading">
              Loading organizations…
            </div>
          )}

          {!isLoadingOrgs && orgError && (
            <div className="px-4 py-3 space-y-2" data-testid="org-switcher-error">
              <p className="text-xs text-red-600 dark:text-red-400">{orgError}</p>
              <button
                onClick={() => listOrgs()}
                className="inline-flex items-center gap-1.5 text-xs font-semibold text-brand-primary hover:text-brand-primary/80"
              >
                <RotateCw className="h-3.5 w-3.5" />
                Try again
              </button>
            </div>
          )}

          {!isLoadingOrgs && !orgError && (
            <div className="max-h-60 overflow-y-auto">
              {orgs.map((org) => (
                <button
                  key={org.id}
                  onClick={() => handleSelect(org.id)}
                  role="menuitem"
                  data-testid={`org-option-${org.id}`}
                  className={`w-full flex items-center justify-between px-4 py-2.5 text-sm text-left transition-colors ${
                    org.id === currentOrg?.id
                      ? 'bg-brand-primary/10 text-brand-primary font-semibold'
                      : 'text-gray-700 dark:text-slate-200 hover:bg-gray-50 dark:hover:bg-slate-700'
                  }`}
                >
                  <span className="truncate">{org.name}</span>
                  <span className="flex items-center gap-2 pl-2 shrink-0">
                    {org.role ? (
                      <span className="text-xs uppercase tracking-wide text-gray-400 dark:text-slate-500">
                        {roleLabel(org.role)}
                      </span>
                    ) : null}
                    {org.id === currentOrg?.id && <span className="h-1.5 w-1.5 rounded-full bg-brand-primary" />}
                  </span>
                </button>
              ))}
              {orgs.length === 0 && (
                <div className="px-4 py-3 text-xs text-gray-400 dark:text-slate-500 italic text-center" data-testid="org-switcher-empty">
                  No organizations yet
                </div>
              )}
            </div>
          )}
        </motion.div>
      )}
    </div>
  );
};

export default OrgSwitcher;
