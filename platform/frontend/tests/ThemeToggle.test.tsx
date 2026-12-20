// SPDX-License-Identifier: MPL-2.0
/**
 * P3b (t_09bd9ab0) — theme toggle contract:
 *  - clicking flips the document data-theme (+ the legacy .dark class) and
 *    persists to localStorage['iacgenie-theme'];
 *  - with no stored preference the initial theme follows prefers-color-scheme
 *    (matchMedia mocked); falls back to dark when matchMedia is unavailable.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import ThemeToggle from '../components/ThemeToggle';
import { useThemeStore, THEME_STORAGE_KEY } from '../store/useThemeStore';

const stubMatchMedia = (prefersDark: boolean) => {
  vi.stubGlobal(
    'matchMedia',
    vi.fn().mockImplementation((query: string) => ({
      matches: query.includes('dark') ? prefersDark : !prefersDark,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  );
};

const html = () => document.documentElement;

beforeEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
  html().removeAttribute('data-theme');
  html().classList.remove('dark');
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('ThemeToggle component', () => {
  it('flips data-theme + the legacy .dark class and persists on click', async () => {
    stubMatchMedia(false);
    useThemeStore.getState().setTheme('dark');
    render(<ThemeToggle />);
    const button = screen.getByTestId('theme-toggle');

    expect(html().getAttribute('data-theme')).toBe('dark');
    expect(html().classList.contains('dark')).toBe(true);

    const user = userEvent.setup();
    await user.click(button);

    expect(html().getAttribute('data-theme')).toBe('light');
    expect(html().classList.contains('dark')).toBe(false);
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe('light');

    await user.click(button);
    expect(html().getAttribute('data-theme')).toBe('dark');
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe('dark');
  });

  it('advertises the theme it will switch to', () => {
    stubMatchMedia(false);
    useThemeStore.getState().setTheme('dark');
    render(<ThemeToggle />);
    expect(screen.getByTestId('theme-toggle')).toHaveAttribute('aria-label', 'Switch to light mode');
  });
});

describe('initial theme resolution', () => {
  /** Fresh module instance → the store re-runs its resolution logic. */
  const loadFreshTheme = async (): Promise<string> => {
    vi.resetModules();
    const mod = await import('../store/useThemeStore');
    return mod.useThemeStore.getState().theme;
  };

  it('follows prefers-color-scheme: dark when nothing is stored', async () => {
    stubMatchMedia(true);
    expect(await loadFreshTheme()).toBe('dark');
    expect(html().getAttribute('data-theme')).toBe('dark');
  });

  it('follows prefers-color-scheme: light when nothing is stored', async () => {
    stubMatchMedia(false);
    expect(await loadFreshTheme()).toBe('light');
    expect(html().getAttribute('data-theme')).toBe('light');
  });

  it('lets a stored preference win over the OS preference', async () => {
    stubMatchMedia(true); // OS prefers dark…
    window.localStorage.setItem(THEME_STORAGE_KEY, 'light'); // …but the user stored light
    expect(await loadFreshTheme()).toBe('light');
  });

  it('falls back to dark when matchMedia is unavailable', async () => {
    vi.stubGlobal('matchMedia', undefined);
    expect(await loadFreshTheme()).toBe('dark');
  });
});