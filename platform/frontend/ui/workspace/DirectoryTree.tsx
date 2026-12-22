// SPDX-License-Identifier: MPL-2.0
/**
 * T3 — sketch 13 sidebar (.files / .dir-head / .dir-badge / .file) as a pure
 * presentational React component. Colors come ONLY from theme tokens
 * (--theme-sidebar-*, --theme-tab-active-*, --theme-info-bg, --theme-ok-bg,
 * --theme-warn-bg, --theme-ai-soft, --theme-panel2, --theme-line*, --theme-tx*).
 * Unwired until T5 — nothing imports this yet.
 */
import { useState } from 'react';
import type { GeneratedFile } from '../../types';
import type { ToolId } from '../../constants/stagePipelines';
import type { DirectoryModel, DirBadge } from './trackModel';

/** Alias matching the card vocabulary — the badge shape is trackModel's DirBadge. */
export type Badge = DirBadge;

export interface DirectoryTreeProps {
  dirs: DirectoryModel[];
  /** Condensed track state per directory, keyed by dir ('tofu/', 'other/', ...). */
  badges: Record<string, Badge>;
  selectedDir: string | null;
  /** Name of the file active INSIDE the selected directory (flat file name). */
  selectedFile: string | null;
  onSelectDir: (dir: DirectoryModel) => void;
  onSelectFile: (file: GeneratedFile) => void;
}

/** Per-track tool tile: label + token colors (tf info / cm ok / chef warn / puppet ai). */
const TILE_BY_TRACK: Record<ToolId, { txt: string; color: string; background: string }> = {
  opentofu: { txt: 'tf', color: 'var(--theme-info)', background: 'var(--theme-info-bg)' },
  ansible: { txt: 'cm', color: 'var(--theme-ok)', background: 'var(--theme-ok-bg)' },
  chef: { txt: 'cm', color: 'var(--theme-warn)', background: 'var(--theme-warn-bg)' },
  puppet: { txt: 'cm', color: 'var(--theme-ai)', background: 'var(--theme-ai-soft)' },
};

/** Neutral tile for track:null directories (prefix-grouped unknown segments). */
const NEUTRAL_TILE = { txt: '··', color: 'var(--theme-tx3)', background: 'var(--theme-panel2)' };

/** dir-badge pill colors per condensed state — tokens only, mirroring sketch 13. */
const BADGE_STYLE_BY_CLS: Record<Badge['cls'], { color: string; background: string }> = {
  ready: { color: 'var(--theme-ai)', background: 'var(--theme-ai-soft)' },
  gate: { color: 'var(--theme-warn)', background: 'var(--theme-warn-bg)' },
  done: { color: 'var(--theme-ok)', background: 'var(--theme-ok-bg)' },
  wait: { color: 'var(--theme-tx4)', background: 'var(--theme-panel2)' },
};

const MONO = 'ui-monospace, Menlo, monospace';

export default function DirectoryTree({
  dirs,
  badges,
  selectedDir,
  selectedFile,
  onSelectDir,
  onSelectFile,
}: DirectoryTreeProps) {
  // Explicit expand toggles layered over "selected dir is always open".
  const [expandedOverrides, setExpandedOverrides] = useState<Record<string, boolean>>({});

  const isOpen = (dir: string): boolean => {
    const override = expandedOverrides[dir];
    return override !== undefined ? override : dir === selectedDir;
  };

  return (
    <nav
      data-testid="directory-tree"
      aria-label="Generated project directories"
      className="files flex flex-col overflow-y-auto"
      style={{
        width: 224,
        flex: '0 0 224px',
        background: 'var(--theme-sidebar-bg)',
        borderRight: '1px solid var(--theme-sidebar-border)',
        padding: '10px 8px',
      }}
    >
      <div
        className="files-title"
        style={{
          fontSize: 9.5,
          fontWeight: 700,
          letterSpacing: '0.13em',
          textTransform: 'uppercase',
          color: 'var(--theme-tx4)',
          padding: '4px 8px 8px',
        }}
      >
        Generated project
      </div>

      {dirs.map(({ dir, track, files }) => {
        const selected = dir === selectedDir;
        const open = isOpen(dir);
        const tile = track ? TILE_BY_TRACK[track] : NEUTRAL_TILE;
        const badge = badges[dir];
        // track:null dirs (no pipeline track) get a DIM placeholder badge.
        const dimmed = track === null || !badge;

        return (
          <div
            key={dir}
            className="dir"
            style={{ marginBottom: 3 }}
            data-open={open ? 'true' : 'false'}
          >
            <button
              type="button"
              className="dir-head flex items-center w-full text-left"
              data-testid={`dir-row-${dir}`}
              data-selected={selected ? 'true' : 'false'}
              aria-expanded={open}
              onClick={() => {
                onSelectDir({ dir, track, files });
                setExpandedOverrides((prev) => ({ ...prev, [dir]: !open }));
              }}
              style={{
                gap: 8,
                padding: '6.5px 8px',
                borderRadius: 8,
                cursor: 'pointer',
                fontSize: 12,
                fontWeight: 600,
                background: selected ? 'var(--theme-tab-active-bg)' : 'transparent',
                color: selected ? 'var(--theme-tx)' : 'var(--theme-tx2)',
                boxShadow: selected ? 'inset 2px 0 0 var(--theme-tab-active-border)' : 'none',
              }}
            >
              <span
                className="dir-chev"
                aria-hidden="true"
                style={{
                  fontSize: 8,
                  color: 'var(--theme-tx4)',
                  width: 9,
                  display: 'inline-block',
                  transform: open ? 'rotate(90deg)' : 'none',
                  transition: 'transform .12s',
                }}
              >
                ▶
              </span>
              <span
                className="dir-ico"
                data-testid={`dir-icon-${dir}`}
                style={{
                  width: 15,
                  height: 15,
                  borderRadius: 4,
                  display: 'grid',
                  placeItems: 'center',
                  fontSize: 8,
                  fontWeight: 800,
                  fontFamily: MONO,
                  flex: '0 0 15px',
                  color: tile.color,
                  background: tile.background,
                }}
              >
                {tile.txt}
              </span>
              <span className="truncate">{dir}</span>
              <span
                className={`dir-badge${dimmed ? ' dir-badge-dim' : ` dir-badge-${badge.cls}`}`}
                data-testid={`dir-badge-${dir}`}
                data-dim={dimmed ? 'true' : 'false'}
                style={{
                  marginLeft: 'auto',
                  fontFamily: MONO,
                  fontSize: 8.5,
                  borderRadius: 9,
                  padding: '1.5px 7px',
                  whiteSpace: 'nowrap',
                  color: dimmed ? 'var(--theme-tx4)' : BADGE_STYLE_BY_CLS[badge.cls].color,
                  background: dimmed ? 'var(--theme-panel2)' : BADGE_STYLE_BY_CLS[badge.cls].background,
                  border: '1px solid var(--theme-line)',
                  opacity: dimmed ? 0.45 : 1,
                }}
              >
                {dimmed ? '—' : badge.txt}
              </span>
            </button>

            {open && (
              <div className="dir-files" style={{ padding: '1px 0 3px' }}>
                {files.map((file) => {
                  const active = selected && selectedFile === file.name;
                  return (
                    <button
                      key={`${dir}:${file.name}`}
                      type="button"
                      className="file flex items-center w-full text-left"
                      data-testid={`dir-file-${file.name}`}
                      data-active={active ? 'true' : 'false'}
                      onClick={(event) => {
                        event.stopPropagation();
                        onSelectFile(file);
                      }}
                      style={{
                        gap: 8,
                        padding: '4.5px 8px 4.5px 26px',
                        borderRadius: 7,
                        fontSize: 11.5,
                        fontFamily: MONO,
                        cursor: 'pointer',
                        color: active ? 'var(--theme-tx)' : 'var(--theme-tx3)',
                        background: active ? 'var(--theme-panel2)' : 'transparent',
                      }}
                    >
                      {file.name}
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        );
      })}

      <div
        className="files-foot"
        style={{
          marginTop: 'auto',
          padding: '10px 8px 2px',
          fontSize: 10,
          color: 'var(--theme-tx4)',
          lineHeight: 1.6,
          borderTop: '1px solid var(--theme-line)',
        }}
      >
        directories come from the generated code — one pipeline track per directory
      </div>
    </nav>
  );
}
