// SPDX-License-Identifier: MPL-2.0
import React, { useState, useRef, useEffect } from 'react';
import { useAppStore } from '../store/useAppStore';
import ProjectDropdown from './ProjectDropdown';
import OrgSwitcher from './OrgSwitcher';
import NotificationBell from './NotificationBell';
import ModelHealthPill from '../components/ModelHealthPill';
import { motion } from 'framer-motion';
import { openCommandPalette } from '../components/CommandPalette';
import { EASE_OUT } from '../lib/motion';
import { Sun, Moon, LogOut, User, Menu, Book, FileCode, Search } from 'lucide-react';

interface TopBarProps {
  onToggleMobileSidebar: () => void;
}

const TopBar: React.FC<TopBarProps> = ({ onToggleMobileSidebar }) => {
  const { user, signOut, navigate } = useAppStore();
  const [isProfileOpen, setIsProfileOpen] = useState(false);
  const profileRef = useRef<HTMLDivElement>(null);
  
  const [isDark, setIsDark] = useState(() => {
    const stored = localStorage.getItem('darkMode');
    if (stored !== null) return stored === 'true';
    return window.matchMedia('(prefers-color-scheme: dark)').matches;
  });

  useEffect(() => {
    document.documentElement.classList.toggle('dark', isDark);
    localStorage.setItem('darkMode', String(isDark));
  }, [isDark]);

  const toggleDark = () => setIsDark((prev) => !prev);

  // NOTE (U1.4): the ⌘K binding moved into components/CommandPalette, which
  // LayoutShell mounts once. Keeping a second listener here would fight it.

  // Handle profile dropdown click outside
  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (profileRef.current && !profileRef.current.contains(event.target as Node)) {
        setIsProfileOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  return (
    <>
      <header className="h-16 border-b border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-4 md:px-6 flex items-center justify-between sticky top-0 z-40 select-none shadow-sm">
        
        {/* Left Side: Mobile Menu Button + Org Switcher + Project Switcher */}
        <div className="flex items-center gap-3">
          <button
            onClick={onToggleMobileSidebar}
            className="p-2 -ml-2 rounded-lg text-slate-500 hover:text-slate-700 dark:hover:text-slate-300 md:hidden hover:bg-slate-50 dark:hover:bg-slate-700 border border-transparent hover:border-slate-200 dark:hover:border-slate-600"
            aria-label="Toggle mobile menu"
          >
            <Menu className="h-5 w-5" />
          </button>
          
          {/* F8.6 — the org switcher is mounted HERE and nowhere else (U0.7:
              one component for both the phone and desktop chrome). Tenant first,
              project second: a project only means something inside an org. */}
          <div className="flex items-center gap-1 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50/60 dark:bg-slate-800/60 p-1" data-testid="top-bar-switcher-group">
            <OrgSwitcher />

            <ProjectDropdown />
          </div>
        </div>

        {/* Right Side: Theme, Notifications, User Menu */}
        <div className="flex items-center gap-2">
          {/* U1.2 — model health dot; opens the existing model config panel */}
          <ModelHealthPill hideWhenHealthy />

          {/* Alert Notification System */}
          <NotificationBell />

          {/* UX-R10 — visible ⌘K trigger. Re-adds the spotlight activator removed in
              568bd3c per supervisor decision; opens the single palette instance that
              LayoutShell mounts through the imperative event bridge. */}
          <button
            type="button"
            onClick={openCommandPalette}
            data-testid="top-bar-search-trigger"
            aria-label="Search pages, projects, runs and actions"
            aria-keyshortcuts="Meta+K Control+K"
            className="flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-semibold text-slate-500 dark:text-slate-400 transition-colors hover:border-slate-300 hover:bg-slate-50 hover:text-slate-600 dark:border-slate-600 dark:bg-slate-900 dark:hover:border-slate-500 dark:hover:bg-slate-700 dark:hover:text-slate-300 sm:w-44 max-md:min-h-[44px] max-md:min-w-[44px]"
          >
            <Search className="h-4 w-4 flex-shrink-0" aria-hidden="true" />
            <span className="hidden flex-1 truncate text-left sm:inline">Search...</span>
            <kbd className="hidden rounded border border-slate-200 bg-slate-100 px-1.5 py-0.5 font-sans text-xs font-bold uppercase tracking-widest text-slate-600 dark:border-slate-600 dark:bg-slate-700 dark:text-slate-300 md:inline-block">
              ⌘K
            </kbd>
          </button>

          <div className="h-6 w-px bg-slate-200 dark:bg-slate-700 mx-1 hidden sm:block" />

          {/* User profile option */}
          <div className="relative" ref={profileRef}>
            <button
              onClick={() => setIsProfileOpen(!isProfileOpen)}
              data-testid="top-bar-user-menu"
              className="flex items-center gap-2 p-1 rounded-lg border border-transparent hover:border-slate-200 dark:hover:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-700 transition min-h-[44px] min-w-[44px] sm:min-h-0 sm:min-w-0"
              aria-label="User avatar profile menu"
            >
              {user?.avatarUrl ? (
                <img
                  src={user.avatarUrl}
                  alt={user?.name || 'User profile'}
                  className="h-8 w-8 rounded-full object-cover ring-1 ring-brand-primary/25"
                />
              ) : (
                <span
                  data-testid="top-bar-avatar-initials"
                  aria-hidden="true"
                  className="flex h-8 w-8 items-center justify-center rounded-full bg-gradient-to-br from-brand-primary to-amber-500 text-sm font-bold text-white ring-1 ring-brand-primary/25"
                >
                  {(user?.name || user?.email || 'U').trim().charAt(0).toUpperCase()}
                </span>
              )}
            </button>

            {isProfileOpen && (
              <motion.div
                initial={{ opacity: 0, scale: 0.96 }}
                animate={{ opacity: 1, scale: 1 }}
                transition={{ duration: 0.15, ease: EASE_OUT }}
                style={{ transformOrigin: 'top right' }}
                className="absolute right-0 mt-2 w-56 rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-800 shadow-xl z-55 overflow-hidden py-1"
                role="menu"
              >
                <div className="px-4 py-2.5 border-b border-slate-100 dark:border-slate-600">
                  <div className="text-xs font-bold text-slate-800 dark:text-slate-100 truncate">{user?.name || 'Iacgenie User'}</div>
                  <div className="text-xs text-slate-500 dark:text-slate-400 truncate mt-0.5">{user?.email || 'user@iacgenie.ai'}</div>
                </div>

                <div className="py-1">
                  <button
                    onClick={() => {
                      setIsProfileOpen(false);
                      navigate('settings');
                    }}
                    role="menuitem"
                    className="w-full flex items-center gap-2 px-4 py-2 text-sm text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700 transition"
                  >
                    <User className="h-4 w-4 text-slate-500 dark:text-slate-400" />
                    <span>Settings</span>
                  </button>
                  {/* P2.1 — Docs + API Reference left the sidebar; they live here now. */}
                  <button
                    onClick={() => {
                      setIsProfileOpen(false);
                      navigate('docs');
                    }}
                    role="menuitem"
                    className="w-full flex items-center gap-2 px-4 py-2 text-sm text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700 transition"
                  >
                    <Book className="h-4 w-4 text-slate-500 dark:text-slate-400" />
                    <span>Documentation</span>
                  </button>
                  <button
                    onClick={() => {
                      setIsProfileOpen(false);
                      navigate('api-docs');
                    }}
                    role="menuitem"
                    className="w-full flex items-center gap-2 px-4 py-2 text-sm text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700 transition"
                  >
                    <FileCode className="h-4 w-4 text-slate-500 dark:text-slate-400" />
                    <span>API Reference</span>
                  </button>
                  <button
                    onClick={toggleDark}
                    role="menuitem"
                    data-testid="theme-toggle-menuitem"
                    className="w-full flex items-center gap-2 px-4 py-2 text-sm text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700 transition"
                  >
                    {isDark ? <Sun className="h-4 w-4 text-slate-400" /> : <Moon className="h-4 w-4 text-slate-400" />}
                    <span>{isDark ? 'Light mode' : 'Dark mode'}</span>
                  </button>
                </div>

                <div className="border-t border-slate-100 dark:border-slate-600 mt-1 pt-1 bg-slate-50/50 dark:bg-slate-700/30">
                  <button
                    onClick={() => {
                      setIsProfileOpen(false);
                      signOut();
                    }}
                    role="menuitem"
                    className="w-full flex items-center gap-2 px-4 py-2.5 text-sm text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950/30 hover:text-red-700 dark:hover:text-red-300 transition font-semibold"
                  >
                    <LogOut className="h-4 w-4 text-red-400 dark:text-red-500" />
                    <span>Sign Out</span>
                  </button>
                </div>
              </motion.div>
            )}
          </div>
        </div>
      </header>

      {/* U1.4: the ⌘K palette is mounted by LayoutShell; this bar only opens it. */}
    </>
  );
};

export default TopBar;
