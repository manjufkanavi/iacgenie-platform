// SPDX-License-Identifier: MPL-2.0
/**
 * T3 — sketch 13 scoped editor tabs (.tabs / .tab): one tab per generated file
 * INSIDE the selected directory, labels prefixed with the directory
 * ('tofu/site.yml'). Horizontal scroll + mono font; the active tab is marked
 * with an inset bottom border in var(--theme-tab-active-border). Colors come
 * ONLY from theme tokens. Unwired until T5.
 */
import type { GeneratedFile } from '../../types';

export interface ScopedTabBarProps {
  /** Selected directory, canonical form with trailing slash ('tofu/', 'other/'). */
  dir: string;
  /** Files belonging to `dir` (flat names per supervisor Q2). */
  files: GeneratedFile[];
  /** Flat name of the active file inside this directory. */
  activeFile: string | null;
  onSelect: (file: GeneratedFile) => void;
}

/** Prefix a flat file name with its directory so tabs read 'tofu/main.tf'. */
export function scopedTabLabel(dir: string, fileName: string): string {
  const prefix = dir.endsWith('/') || dir === '' ? dir : `${dir}/`;
  return `${prefix}${fileName}`;
}

const MONO = 'ui-monospace, Menlo, monospace';

export default function ScopedTabBar({ dir, files, activeFile, onSelect }: ScopedTabBarProps) {
  if (files.length === 0) return null;

  return (
    <div
      role="tablist"
      aria-label={`Files in ${dir}`}
      data-testid="scoped-tabbar"
      className="tabs flex overflow-x-auto"
      style={{
        flex: '0 0 36px',
        borderBottom: '1px solid var(--theme-line)',
        background: 'var(--theme-panel)',
        overflowX: 'auto',
      }}
    >
      {files.map((file) => {
        const active = file.name === activeFile;
        return (
          <button
            key={`${dir}:${file.name}`}
            type="button"
            role="tab"
            aria-selected={active}
            data-testid={`scoped-tab-${file.name}`}
            data-active={active ? 'true' : 'false'}
            onClick={() => onSelect(file)}
            className="tab flex items-center cursor-pointer"
            style={{
              padding: '0 16px',
              fontSize: 11.5,
              fontFamily: MONO,
              whiteSpace: 'nowrap',
              borderRight: '1px solid var(--theme-line)',
              background: active ? 'var(--theme-tab-active-bg)' : 'var(--theme-tab-inactive-bg)',
              color: active ? 'var(--theme-tx)' : 'var(--theme-tab-inactive-text)',
              boxShadow: active ? 'inset 0 -2px 0 var(--theme-tab-active-border)' : 'none',
            }}
          >
            {scopedTabLabel(dir, file.name)}
          </button>
        );
      })}
    </div>
  );
}
