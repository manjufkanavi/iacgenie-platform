// SPDX-License-Identifier: MPL-2.0
/**
 * T3 — ScopedTabBar (sketch 13 .tabs): dir-prefixed mono labels, horizontal
 * scroll, active-tab inset bottom border, selection callback.
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { GeneratedFile } from '../types';
import ScopedTabBar, { scopedTabLabel } from '../ui/workspace/ScopedTabBar';

const f = (name: string): GeneratedFile => ({ name, language: 'hcl', content: '' });

const FILES: GeneratedFile[] = [f('main.tf'), f('versions.tf'), f('outputs.tf')];

const renderBar = (overrides: Partial<React.ComponentProps<typeof ScopedTabBar>> = {}) => {
  const props = {
    dir: 'tofu/',
    files: FILES,
    activeFile: null as string | null,
    onSelect: vi.fn(),
    ...overrides,
  };
  render(<ScopedTabBar {...props} />);
  return props;
};

describe('ScopedTabBar — rendering', () => {
  it('renders the tab bar and one tab per file with a dir-prefixed label', () => {
    renderBar();
    const bar = screen.getByTestId('scoped-tabbar');
    expect(bar).toBeInTheDocument();
    expect(screen.getByTestId('scoped-tab-main.tf').textContent).toBe('tofu/main.tf');
    expect(screen.getByTestId('scoped-tab-versions.tf').textContent).toBe('tofu/versions.tf');
    expect(screen.getByTestId('scoped-tab-outputs.tf').textContent).toBe('tofu/outputs.tf');
  });

  it('labels tolerate a dir without trailing slash', () => {
    expect(scopedTabLabel('tofu', 'site.yml')).toBe('tofu/site.yml');
    expect(scopedTabLabel('tofu/', 'site.yml')).toBe('tofu/site.yml');
  });

  it('scrolls horizontally and uses a mono font', () => {
    renderBar();
    const bar = screen.getByTestId('scoped-tabbar');
    expect(bar.style.overflowX).toBe('auto');
    expect(screen.getByTestId('scoped-tab-main.tf').style.fontFamily).toContain('monospace');
  });

  it('renders nothing when the directory has no files', () => {
    renderBar({ files: [] });
    expect(screen.queryByTestId('scoped-tabbar')).toBeNull();
  });
});

describe('ScopedTabBar — active tab + selection', () => {
  it('highlights the active tab with the inset bottom border token', () => {
    renderBar({ activeFile: 'versions.tf' });
    const active = screen.getByTestId('scoped-tab-versions.tf');
    const inactive = screen.getByTestId('scoped-tab-main.tf');
    expect(active).toHaveAttribute('aria-selected', 'true');
    expect(active).toHaveAttribute('data-active', 'true');
    expect(inactive).toHaveAttribute('aria-selected', 'false');
    expect(active.style.boxShadow).toContain('inset 0 -2px 0');
    expect(active.style.boxShadow).toContain('var(--theme-tab-active-border)');
    expect(active.style.background).toBe('var(--theme-tab-active-bg)');
    expect(inactive.style.boxShadow).toBe('none');
  });

  it('clicking a tab calls onSelect with the clicked file', async () => {
    const { onSelect } = renderBar();
    await userEvent.click(screen.getByTestId('scoped-tab-main.tf'));
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect).toHaveBeenCalledWith(FILES[0]);
  });
});
