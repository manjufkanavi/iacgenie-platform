// SPDX-License-Identifier: MPL-2.0
/**
 * F3 (kanban t_821ebb0a) — theme initial-state divergence regression contract.
 *
 * P5a J4 caveat: the FIRST toggle click wrote localStorage['iacgenie-theme']
 * without a visible flip because layout/Header.tsx ran a parallel 'darkMode'
 * controller that stripped .dark while the store kept data-theme='dark'.
 * These tests pin the post-fix invariant: useThemeStore is the single source
 * of truth on every surface, and one click moves applied + persisted + store
 * value together.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const html = () => document.documentElement;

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

interface BootOptions {
  /** Value for the canonical 'iacgenie-theme' key before boot (null/absent = unset). */
  stored?: 'dark' | 'light' | null;
  /** Value for the legacy pre-P3b 'darkMode' key before boot (null/absent = unset). */
  legacyDarkMode?: string | null;
  osPrefersDark: boolean;
}

/**
 * Fresh store boot: wipe env, seed keys, stub the OS preference, then
 * re-evaluate the store module so resolveInitialTheme() and the module-load
 * applyThemeToDom() run against this environment. The setItem spy is installed
 * after seeding and before evaluation: it captures boot-time writes but not
 * the seed writes. Import components AFTER this helper so they bind the fresh
 * store instance.
 */
const freshBoot = async (opts: BootOptions) => {
  vi.resetModules();
  window.localStorage.clear();
  html().removeAttribute('data-theme');
  html().classList.remove('dark');
  if (opts.stored != null) window.localStorage.setItem('iacgenie-theme', opts.stored);
  if (opts.legacyDarkMode != null) window.localStorage.setItem('darkMode', opts.legacyDarkMode);
  const setSpy = vi.spyOn(Storage.prototype, 'setItem');
  stubMatchMedia(opts.osPrefersDark);
  const storeMod = await import('../store/useThemeStore');
  return { storeMod, setSpy };
};

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.localStorage.clear();
  html().removeAttribute('data-theme');
  html().classList.remove('dark');
});

describe('T1 — P5a first-click sequence (fresh boot, OS prefers dark)', () => {
  it('boots dark and applies it to the DOM without any click', async () => {
    const { storeMod, setSpy } = await freshBoot({ stored: null, osPrefersDark: true });

    expect(storeMod.useThemeStore.getState().theme).toBe('dark');
    expect(html().getAttribute('data-theme')).toBe('dark');
    expect(html().classList.contains('dark')).toBe(true);
    // resolution never persists; boot writes nothing
    expect(window.localStorage.getItem('iacgenie-theme')).toBeNull();
    expect(setSpy).not.toHaveBeenCalled();
  });

  it('the FIRST click moves applied, persisted and store together (the J4 fix)', async () => {
    const { storeMod } = await freshBoot({ stored: null, osPrefersDark: true });
    const { default: ThemeToggle } = await import('../components/ThemeToggle');
    render(<ThemeToggle />);

    const user = userEvent.setup();
    await user.click(screen.getByTestId('theme-toggle'));

    // one interaction — all four move together; this is what J4 observed as
    // "storage written, nothing flipped" on the first click.
    expect(storeMod.useThemeStore.getState().theme).toBe('light');
    expect(html().getAttribute('data-theme')).toBe('light');
    expect(html().classList.contains('dark')).toBe(false);
    expect(window.localStorage.getItem('iacgenie-theme')).toBe('light');

    // and the round trip still closes (second click restores dark)
    await user.click(screen.getByTestId('theme-toggle'));
    expect(storeMod.useThemeStore.getState().theme).toBe('dark');
    expect(html().getAttribute('data-theme')).toBe('dark');
    expect(html().classList.contains('dark')).toBe(true);
    expect(window.localStorage.getItem('iacgenie-theme')).toBe('dark');
  });
});

describe('T2 — stored preference wins at boot, key untouched until user acts', () => {
  it('applies stored light over OS-dark with no click and writes nothing', async () => {
    const { storeMod, setSpy } = await freshBoot({ stored: 'light', osPrefersDark: true });

    expect(setSpy).not.toHaveBeenCalled(); // boot is read-only w.r.t. storage
    expect(storeMod.useThemeStore.getState().theme).toBe('light');
    expect(html().getAttribute('data-theme')).toBe('light');
    expect(html().classList.contains('dark')).toBe(false);
    expect(window.localStorage.getItem('iacgenie-theme')).toBe('light');
  });
});

describe('T3 — Header must not resurrect the legacy darkMode controller', () => {
  it('mounting Header leaves the store-driven DOM intact and writes no theme key', async () => {
    const { storeMod, setSpy } = await freshBoot({
      stored: 'dark',
      legacyDarkMode: 'false',
      osPrefersDark: true,
    });
    expect(html().getAttribute('data-theme')).toBe('dark');
    expect(html().classList.contains('dark')).toBe(true);
    setSpy.mockClear();

    const { default: Header } = await import('../layout/Header');
    render(<Header onNavigate={vi.fn()} />);

    // pre-fix: Header's mount effect stripped .dark here and rewrote 'darkMode'
    expect(html().classList.contains('dark')).toBe(true);
    expect(html().getAttribute('data-theme')).toBe('dark');
    expect(storeMod.useThemeStore.getState().theme).toBe('dark');
    expect(setSpy).not.toHaveBeenCalled();
  });

  it('clicking Header persists via iacgenie-theme and flips atomically', async () => {
    await freshBoot({ stored: 'dark', legacyDarkMode: 'false', osPrefersDark: true });
    const { default: Header } = await import('../layout/Header');
    render(<Header onNavigate={vi.fn()} />);

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: 'Toggle dark mode' }));

    expect(html().getAttribute('data-theme')).toBe('light');
    expect(html().classList.contains('dark')).toBe(false);
    expect(window.localStorage.getItem('iacgenie-theme')).toBe('light');
    expect(window.localStorage.getItem('darkMode')).toBe('false'); // legacy untouched
  });
});

describe('T4 — Header and ThemeToggle observe the same store', () => {
  it('flipping one toggle updates the other icon/aria state', async () => {
    await freshBoot({ stored: null, legacyDarkMode: 'true', osPrefersDark: true });
    const { default: Header } = await import('../layout/Header');
    const { default: ThemeToggle } = await import('../components/ThemeToggle');
    render(
      <>
        <Header onNavigate={vi.fn()} />
        <ThemeToggle />
      </>,
    );

    const headerToggle = screen.getByRole('button', { name: 'Toggle dark mode' });
    const themeToggle = screen.getByTestId('theme-toggle');
    const headerIconClass = () =>
      headerToggle.querySelector('svg')?.getAttribute('class') ?? '';

    // store boots dark (OS): Header shows Sun, ThemeToggle offers light
    expect(headerIconClass()).toContain('lucide-sun');
    expect(themeToggle).toHaveAttribute('aria-label', 'Switch to light mode');

    const user = userEvent.setup();
    await user.click(themeToggle);

    // ONE store flip drives BOTH components (pre-fix: Header stayed Sun)
    expect(headerIconClass()).toContain('lucide-moon');
    expect(themeToggle).toHaveAttribute('aria-label', 'Switch to dark mode');
    expect(html().getAttribute('data-theme')).toBe('light');

    await user.click(headerToggle);

    expect(headerIconClass()).toContain('lucide-sun');
    expect(themeToggle).toHaveAttribute('aria-label', 'Switch to light mode');
    expect(html().getAttribute('data-theme')).toBe('dark');
    expect(html().classList.contains('dark')).toBe(true);
    expect(window.localStorage.getItem('iacgenie-theme')).toBe('dark');
    expect(window.localStorage.getItem('darkMode')).toBe('true'); // never touched
  });
});
