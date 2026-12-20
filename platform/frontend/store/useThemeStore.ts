// SPDX-License-Identifier: MPL-2.0
/**
 * useThemeStore — P3b (card t_09bd9ab0): light/dark theme state.
 *
 * Single source of truth for the active theme. Resolution order:
 *   1. localStorage['iacgenie-theme'] (explicit user choice)
 *   2. prefers-color-scheme via matchMedia (OS preference)
 *   3. 'dark' — the app baseline, also used when matchMedia is unavailable
 *      (older browsers / some jsdom setups).
 *
 * Every change pushes the theme onto the DOM:
 *   - document.documentElement[data-theme] = theme  → styles/theme.css tokens
 *   - `.dark` class synced on documentElement       → Tailwind `darkMode: 'class'`
 *     utilities and the legacy tokens.css `.dark` overrides keep working
 *     until they are migrated onto the --theme-* tokens.
 */
import { create } from 'zustand';

export type Theme = 'dark' | 'light';

export const THEME_STORAGE_KEY = 'iacgenie-theme';

/** Resolve the initial theme: stored preference > OS preference > dark baseline. */
export function resolveInitialTheme(): Theme {
  try {
    const stored = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (stored === 'dark' || stored === 'light') return stored;
  } catch {
    /* storage unavailable (private mode etc.) — fall through */
  }
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  return 'dark';
}

/** Push the theme onto the DOM. Guarded for non-browser contexts. */
export function applyThemeToDom(theme: Theme): void {
  if (typeof document === 'undefined') return;
  const root = document.documentElement;
  root.setAttribute('data-theme', theme);
  // Legacy sync: Tailwind `darkMode: 'class'` + tokens.css `.dark` block.
  root.classList.toggle('dark', theme === 'dark');
}

interface ThemeState {
  theme: Theme;
  setTheme: (theme: Theme) => void;
  toggleTheme: () => void;
}

export const useThemeStore = create<ThemeState>((set, get) => ({
  theme: resolveInitialTheme(),
  setTheme: (theme) => {
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      /* non-fatal: the theme still applies for this session */
    }
    applyThemeToDom(theme);
    set({ theme });
  },
  toggleTheme: () => {
    get().setTheme(get().theme === 'dark' ? 'light' : 'dark');
  },
}));

// Apply once at module load so the correct palette paints even before
// ThemeToggle mounts (and consistently for tests importing the store).
applyThemeToDom(useThemeStore.getState().theme);