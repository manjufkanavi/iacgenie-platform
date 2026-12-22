// SPDX-License-Identifier: MPL-2.0
/**
 * T3 — DirectoryTree (sketch 13 sidebar): badge classes per state, selection
 * callbacks, dim badge for track:null dirs, tool tiles, expandable file rows.
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { GeneratedFile } from '../types';
import type { DirectoryModel } from '../ui/workspace/trackModel';
import DirectoryTree, { type Badge } from '../ui/workspace/DirectoryTree';

const f = (name: string): GeneratedFile => ({ name, language: 'text', content: '' });

const DIRS: DirectoryModel[] = [
  { dir: 'tofu/', track: 'opentofu', files: [f('main.tf'), f('versions.tf')] },
  { dir: 'ansible/', track: 'ansible', files: [f('site.yml')] },
  { dir: 'chef/', track: 'chef', files: [f('default.rb')] },
  { dir: 'puppet/', track: 'puppet', files: [f('init.pp')] },
  { dir: 'other/', track: null, files: [f('README.md')] },
];

const BADGES: Record<string, Badge> = {
  'tofu/': { cls: 'ready', txt: 'ready' },
  'ansible/': { cls: 'gate', txt: 'approve' },
  'chef/': { cls: 'done', txt: 'done' },
  'puppet/': { cls: 'wait', txt: 'waiting' },
};

const renderTree = (overrides: Partial<React.ComponentProps<typeof DirectoryTree>> = {}) => {
  const props = {
    dirs: DIRS,
    badges: BADGES,
    selectedDir: null as string | null,
    selectedFile: null as string | null,
    onSelectDir: vi.fn(),
    onSelectFile: vi.fn(),
    ...overrides,
  };
  render(<DirectoryTree {...props} />);
  return props;
};

describe('DirectoryTree — chrome', () => {
  it('renders the "Generated project" title, the tree root and the footer note', () => {
    renderTree();
    expect(screen.getByTestId('directory-tree')).toBeInTheDocument();
    expect(screen.getByText('Generated project')).toBeInTheDocument();
    expect(
      screen.getByText('directories come from the generated code — one pipeline track per directory')
    ).toBeInTheDocument();
  });

  it('renders one dir row per directory with its canonical name', () => {
    renderTree();
    for (const { dir } of DIRS) {
      expect(screen.getByTestId(`dir-row-${dir}`)).toBeInTheDocument();
    }
  });
});

describe('DirectoryTree — badge classes per state', () => {
  it.each([
    ['tofu/', 'ready'],
    ['ansible/', 'gate'],
    ['chef/', 'done'],
    ['puppet/', 'wait'],
  ] as const)('%s carries the %s badge class + condensed text', (dir, cls) => {
    renderTree();
    const badge = screen.getByTestId(`dir-badge-${dir}`);
    expect(badge).toHaveClass('dir-badge', `dir-badge-${cls}`);
    expect(badge).toHaveAttribute('data-dim', 'false');
    expect(badge.textContent).toBe(BADGES[dir].txt);
  });

  it('dims the badge for track:null directories (no pipeline state exists)', () => {
    renderTree();
    const badge = screen.getByTestId('dir-badge-other/');
    expect(badge).toHaveClass('dir-badge', 'dir-badge-dim');
    expect(badge).not.toHaveClass('dir-badge-ready', 'dir-badge-gate', 'dir-badge-done', 'dir-badge-wait');
    expect(badge).toHaveAttribute('data-dim', 'true');
    expect(badge).toHaveStyle({ opacity: '0.45' });
    expect(badge.textContent).toBe('—');
  });

  it('dims the badge when a tracked dir has no badge entry yet', () => {
    renderTree({ badges: {} });
    expect(screen.getByTestId('dir-badge-tofu/')).toHaveClass('dir-badge-dim');
  });

  it('badge colors come from theme tokens only (ai/warn/ok/tx4 soft pairs)', () => {
    renderTree();
    const ready = screen.getByTestId('dir-badge-tofu/');
    expect(ready.style.color).toBe('var(--theme-ai)');
    expect(ready.style.background).toBe('var(--theme-ai-soft)');
    expect(screen.getByTestId('dir-badge-chef/').style.color).toBe('var(--theme-ok)');
  });
});

describe('DirectoryTree — tool tiles', () => {
  it('tf tile in info colors for opentofu, cm tiles for the CM tracks', () => {
    renderTree();
    expect(screen.getByTestId('dir-icon-tofu/').textContent).toBe('tf');
    expect(screen.getByTestId('dir-icon-tofu/').style.color).toBe('var(--theme-info)');
    expect(screen.getByTestId('dir-icon-tofu/').style.background).toBe('var(--theme-info-bg)');
    expect(screen.getByTestId('dir-icon-ansible/').textContent).toBe('cm');
    expect(screen.getByTestId('dir-icon-ansible/').style.color).toBe('var(--theme-ok)');
    expect(screen.getByTestId('dir-icon-chef/').style.color).toBe('var(--theme-warn)');
    expect(screen.getByTestId('dir-icon-puppet/').style.color).toBe('var(--theme-ai)');
  });
});

describe('DirectoryTree — selection callbacks', () => {
  it('clicking a dir head calls onSelectDir with the full directory model', async () => {
    const { onSelectDir } = renderTree();
    await userEvent.click(screen.getByTestId('dir-row-tofu/'));
    expect(onSelectDir).toHaveBeenCalledTimes(1);
    expect(onSelectDir).toHaveBeenCalledWith(DIRS[0]);
  });

  it('file rows are hidden until the dir is expanded, then selectable', async () => {
    renderTree();
    expect(screen.queryByTestId('dir-file-main.tf')).toBeNull();
    await userEvent.click(screen.getByTestId('dir-row-tofu/'));
    expect(screen.getByTestId('dir-file-main.tf')).toBeInTheDocument();
    expect(screen.getByTestId('dir-file-versions.tf')).toBeInTheDocument();
  });

  it('clicking a file row calls onSelectFile with the file and NOT onSelectDir', async () => {
    const { onSelectDir, onSelectFile } = renderTree();
    await userEvent.click(screen.getByTestId('dir-row-tofu/'));
    await userEvent.click(screen.getByTestId('dir-file-main.tf'));
    expect(onSelectFile).toHaveBeenCalledWith(DIRS[0].files[0]);
    expect(onSelectDir).toHaveBeenCalledTimes(1); // only the dir-head click
  });

  it('marks the selected dir + active file and highlights via tokens', async () => {
    renderTree({ selectedDir: 'tofu/', selectedFile: 'main.tf' });
    expect(screen.getByTestId('dir-row-tofu/')).toHaveAttribute('data-selected', 'true');
    expect(screen.getByTestId('dir-row-ansible/')).toHaveAttribute('data-selected', 'false');
    const fileRow = screen.getByTestId('dir-file-main.tf'); // selected dir auto-expands
    expect(fileRow).toHaveAttribute('data-active', 'true');
    expect(fileRow.style.background).toBe('var(--theme-panel2)');
    expect(screen.getByTestId('dir-row-tofu/').style.boxShadow).toContain(
      'var(--theme-tab-active-border)'
    );
  });
});
