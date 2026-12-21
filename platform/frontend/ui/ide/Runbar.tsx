// SPDX-License-Identifier: MPL-2.0
/**
 * Runbar — 36px command bar for the IDE Pro shell (campaign T3).
 *
 * Presentational and props-driven only: no fetching, no store access, no
 * execution logic. Stage metadata is NEVER re-declared here — tracks and
 * stages come from constants/stagePipelines.ts (resolvePipeline + TRACK_TITLES),
 * the read-only source of truth. Hosts own stage state and pass it in via
 * `stageStates` / `scanStatus` / `pendingApprovalStageId`.
 *
 * Layout per the approved sketch (iacgenie-ui-sketches/04-ide-pro/index.html):
 *   [▶ Run ▾]  [stage chips …]  <spacer>  [scan pill]  [⚡ Approve & apply]
 * All colors come from --theme-* tokens (dark + light blocks in styles/theme.css).
 */
import React, { useEffect, useRef, useState } from 'react';
import { resolvePipeline, TRACK_TITLES } from '../../constants/stagePipelines';
import type { StageDef, ToolId } from '../../constants/stagePipelines';

/** Security-scan status surfaced by the runbar pill. */
export type RunbarScanStatus = 'idle' | 'running' | 'pass' | 'fail' | 'off';

/** Per-stage run state consumed by chips + menu gating. Keyed by stage id. */
export interface RunbarStageState {
  /** Runner status vocabulary (ToolRunStatus + any host extension). */
  status: string;
  running?: boolean;
}

export interface RunbarProps {
  /** Project CM election ('ansible'|'chef'|'puppet'|'none'|null) — resolves the tracks. */
  cmTool: string | null;
  /**
   * Flat stage list rendered as always-visible chips. Optional — defaults to
   * the flattened resolvePipeline(cmTool) tracks (infra + elected CM).
   */
  stages?: StageDef[];
  /** Per-stage-id run state (done/running/pending visuals + prerequisite gating). */
  stageStates: Record<string, RunbarStageState>;
  /** Security scan status rendered by the pill. */
  scanStatus: RunbarScanStatus;
  /** When set (non-null), the "⚡ Approve & apply" button appears. */
  pendingApprovalStageId?: string | null;
  /** Run-menu item / chip selection. */
  onRunStage: (stageId: string) => void;
  /** "⚡ Approve & apply" click. */
  onRequestDeploy: () => void;
  /** Scan-pill click (optional — pill renders inert without it). */
  onOpenScan?: () => void;
}

const SCAN_PILL_META: Record<RunbarScanStatus, { label: string; color: string }> = {
  idle: { label: 'scan: idle', color: 'var(--theme-tx3)' },
  running: { label: 'scan: running', color: 'var(--theme-warn)' },
  pass: { label: 'scan: pass', color: 'var(--theme-ok)' },
  fail: { label: 'scan: fail', color: 'var(--theme-err)' },
  off: { label: 'scan: off', color: 'var(--theme-tx4)' },
};

const isDone = (state: RunbarStageState | undefined): boolean =>
  state?.status === 'success' || state?.status === 'done';

const isRunning = (state: RunbarStageState | undefined): boolean =>
  Boolean(state?.running) || state?.status === 'running';

const Runbar: React.FC<RunbarProps> = ({
  cmTool,
  stages,
  stageStates,
  scanStatus,
  pendingApprovalStageId = null,
  onRunStage,
  onRequestDeploy,
  onOpenScan,
}) => {
  const [menuOpen, setMenuOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);

  // Close the Run dropdown on outside mousedown / Escape — same discipline as
  // the other prop-driven menus in the shell.
  useEffect(() => {
    if (!menuOpen) return undefined;
    const onPointerDown = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setMenuOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setMenuOpen(false);
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [menuOpen]);

  // Stage metadata comes ONLY from the pipeline catalog — never re-declared.
  const tracks = resolvePipeline(cmTool);
  const resolvedStages: StageDef[] = tracks.flatMap((track) => track.stages);
  const chipStages: StageDef[] = stages ?? resolvedStages;

  const prereqsMet = (def: StageDef): boolean =>
    def.prerequisites.every((pre) => isDone(stageStates[pre]));

  const selectStage = (stageId: string) => {
    setMenuOpen(false);
    onRunStage(stageId);
  };

  return (
    <div
      ref={rootRef}
      data-testid="runbar"
      aria-label="Runbar"
      className="flex items-center gap-1.5 px-2.5 shrink-0"
      style={{
        height: 36,
        background: 'var(--theme-panel)',
        borderBottom: '1px solid var(--theme-line)',
      }}
    >
      {/* --- ▶ Run dropdown ------------------------------------------------ */}
      <div className="relative">
        <button
          type="button"
          data-testid="run-menu-toggle"
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          onClick={() => setMenuOpen((open) => !open)}
          className="flex items-center gap-1.5 h-[26px] px-3 rounded-md cursor-pointer text-[11.5px] font-semibold"
          style={{
            border: '1px solid var(--theme-ai)',
            background: 'var(--theme-ai-soft)',
            color: 'var(--theme-ai)',
          }}
        >
          ▶ Run<span className="text-[8px]">▼</span>
        </button>
        {menuOpen && (
          <div
            role="menu"
            data-testid="run-menu"
            onClick={(event) => event.stopPropagation()}
            className="absolute top-[30px] left-0 w-[260px] rounded-lg p-1 z-40 shadow-lg overflow-y-auto max-h-[320px]"
            style={{
              background: 'var(--theme-panel2)',
              border: '1px solid var(--theme-line2)',
              boxShadow: '0 8px 24px rgba(0,0,0,.5)',
            }}
          >
            {tracks.map(({ tool, stages: trackStages }) => (
              <div key={tool}>
                <div
                  className="font-mono font-semibold text-[9px] uppercase tracking-wider px-2 pt-1.5 pb-0.5"
                  style={{ color: 'var(--theme-tx4)' }}
                >
                  {TRACK_TITLES[tool as ToolId].title}
                </div>
                {trackStages.map((def) => {
                  const enabled = prereqsMet(def);
                  return (
                    <button
                      key={`${tool}/${def.id}`}
                      type="button"
                      role="menuitem"
                      data-testid={`run-menu-item-${def.id}`}
                      disabled={!enabled}
                      title={enabled ? def.cmd : `Prerequisites unmet: ${def.prerequisites.join(', ') || '—'}`}
                      onClick={() => selectStage(def.id)}
                      className="w-full flex items-center gap-2 px-2 py-1.5 rounded-md text-left text-[11.5px] disabled:opacity-40 disabled:cursor-not-allowed"
                      style={{
                        color: 'var(--theme-tx2)',
                        cursor: enabled ? 'pointer' : 'not-allowed',
                      }}
                    >
                      <span style={{ color: 'var(--theme-tx3)' }}>{def.glyph}</span>
                      <span>{def.label}</span>
                      <span className="font-mono text-[9.5px] truncate" style={{ color: 'var(--theme-tx4)' }}>
                        {def.cmd}
                      </span>
                      {def.requiresApproval && (
                        <span className="ml-auto font-mono text-[9px]" style={{ color: 'var(--theme-tx4)' }}>
                          ⌘↵
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* --- Always-visible stage chips ------------------------------------ */}
      <div data-testid="stage-chips" className="flex items-center gap-0.5 ml-1.5 overflow-x-auto">
        {chipStages.map((def) => {
          const state = stageStates[def.id];
          const done = isDone(state);
          const running = !done && isRunning(state);
          const failed = !done && !running && state?.status === 'failed';
          const color = done
            ? 'var(--theme-ok)'
            : running
              ? 'var(--theme-warn)'
              : failed
                ? 'var(--theme-err)'
                : 'var(--theme-tx3)';
          return (
            <button
              key={def.id}
              type="button"
              data-testid={`stage-chip-${def.id}`}
              data-state={done ? 'done' : running ? 'running' : failed ? 'failed' : 'pending'}
              title={`${def.label} · ${def.cmd}`}
              onClick={() => selectStage(def.id)}
              className="flex items-center gap-1 h-6 px-2 rounded-md font-mono text-[10.5px] whitespace-nowrap"
              style={{
                color,
                border: `1px solid ${
                  running ? 'var(--theme-warn)' : 'transparent'
                }`,
                background: running ? 'var(--theme-warn-bg)' : undefined,
              }}
            >
              {running ? (
                <span
                  aria-hidden
                  className="inline-block w-2.5 h-2.5 rounded-full animate-spin"
                  style={{
                    border: '1.5px solid var(--theme-warn)',
                    borderTopColor: 'transparent',
                  }}
                />
              ) : done ? (
                <span aria-hidden>✓</span>
              ) : (
                <span aria-hidden style={{ opacity: 0.7 }}>{def.glyph}</span>
              )}
              {def.label}
            </button>
          );
        })}
      </div>

      <div className="flex-1" />

      {/* --- Scan status pill ---------------------------------------------- */}
      <button
        type="button"
        data-testid="scan-pill"
        data-status={scanStatus}
        onClick={() => onOpenScan?.()}
        className="flex items-center gap-1.5 h-[26px] px-2.5 rounded-md font-mono text-[10.5px]"
        style={{
          border: '1px solid var(--theme-line)',
          background: 'var(--theme-panel2)',
          color: SCAN_PILL_META[scanStatus]?.color ?? 'var(--theme-tx3)',
          cursor: onOpenScan ? 'pointer' : 'default',
        }}
      >
        {SCAN_PILL_META[scanStatus]?.label ?? scanStatus}
      </button>

      {/* --- Approve & apply (only when a requiresApproval stage is pending) */}
      {pendingApprovalStageId ? (
        <button
          type="button"
          data-testid="approve-apply-btn"
          onClick={onRequestDeploy}
          className="flex items-center gap-1.5 h-[26px] px-3 rounded-md text-[11.5px] font-semibold"
          style={{
            border: '1px solid var(--theme-ok)',
            background: 'var(--theme-ok)',
            color: 'var(--theme-bg)',
          }}
        >
          ⚡ Approve &amp; apply
        </button>
      ) : null}
    </div>
  );
};

export default Runbar;
