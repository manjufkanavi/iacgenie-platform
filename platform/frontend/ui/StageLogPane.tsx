// SPDX-License-Identifier: MPL-2.0
/**
 * StageLogPane — per-stage log tabs for the bottom dock (card T3).
 *
 * One sub-tab per stage of the ACTIVE track. Body is a terminal-style
 * monospace view with a line-number gutter; content comes from
 * `runs[tool].lastResults[stageId]` (stdout_tail + stderr_tail, plus the
 * stage errorLog on failure). "Streaming" = re-render as useStageRuns polls
 * land (tails grow) while a live 100ms tick keeps elapsed-time honest.
 *
 * Failure auto-focus: when a stage flips to `failed`, this pane switches its
 * sub-tab to that stage and scrolls to the FIRST error line
 * (stderr_tail, then errorLog; first line matching /error|fatal|panic|failed|✗|×/i,
 * fallback: first non-empty line).
 *
 * Anchors: every line carries `id=logline-${tool}-${stageId}-${n}` and
 * `data-line={n}`; the copy-link button copies `${origin}${pathname}#L${n}`,
 * and `#L<n>` in the URL hash (on mount + `hashchange`) scrolls/highlights.
 *
 * Purely props-driven (prop-drilled from MonacoWorkspacePanel); no fetching.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link2, TerminalSquare } from 'lucide-react';
import toast from 'react-hot-toast';
import type { ToolId } from '../constants/stagePipelines';
import type { ToolRunState, ToolRunStage } from '../hooks/useStageRuns';
import type { StageTrack } from './StageRunner';

export interface StageLogPaneProps {
  /** From resolvePipeline(cmTool) — same tracks StageRunner consumes. */
  tracks: StageTrack[];
  /** Keyed by tool, from useStageRuns. */
  runs: Record<string, ToolRunState>;
  /** Tool whose stages own the sub-tabs. Absent → first track. */
  activeTool?: ToolId;
  className?: string;
}

/** First-error-line heuristic (shared vocabulary with StageRunner failures). */
const ERROR_LINE_RE = /(error|fatal|panic|failed|✗|×)/i;
/** Hash deep-link shape produced by the copy-link buttons. */
const HASH_LINE_RE = /#L(\d+)/;

/** Flatten one stage's captured output into terminal lines. */
export function buildStageLines(
  stage: ToolRunStage | undefined,
  result: { stdout_tail?: string; stderr_tail?: string } | undefined,
): string[] {
  const lines: string[] = [];
  const stdout = typeof result?.stdout_tail === 'string' ? result.stdout_tail.replace(/\n+$/, '') : '';
  const stderr = typeof result?.stderr_tail === 'string' ? result.stderr_tail.replace(/\n+$/, '') : '';
  if (stdout) lines.push(...stdout.split('\n'));
  if (stderr) lines.push(...stderr.split('\n'));
  if (stage?.status === 'failed' && typeof stage.errorLog === 'string' && stage.errorLog.trim()) {
    if (lines.length) lines.push('');
    lines.push(...stage.errorLog.replace(/\n+$/, '').split('\n'));
  }
  return lines;
}

/** Index of the line a failure auto-focus should land on (-1 = nothing to show). */
export function findFirstErrorLine(lines: string[]): number {
  for (let i = 0; i < lines.length; i += 1) {
    if (ERROR_LINE_RE.test(lines[i])) return i;
  }
  for (let i = 0; i < lines.length; i += 1) {
    if (lines[i].trim()) return i;
  }
  return -1;
}

const StageLogPane: React.FC<StageLogPaneProps> = ({ tracks, runs, activeTool, className = '' }) => {
  const track = useMemo(
    () => tracks.find((t) => t.tool === (activeTool ?? tracks[0]?.tool)) ?? tracks[0],
    [tracks, activeTool],
  );
  const tool = track?.tool;
  const state = tool ? runs[tool] : undefined;

  // Per-tool selected stage id (manual clicks stick; undefined = auto).
  const [selectedByTool, setSelectedByTool] = useState<Record<string, string>>({});
  const [highlightLine, setHighlightLine] = useState<number | null>(null);
  const [, setTick] = useState(0);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  // True once the user scrolls AWAY from the bottom — suspends auto-follow.
  const userScrolledUpRef = useRef(false);
  // Previous statuses keyed `${tool}:${stageId}` — detects failed transitions.
  const prevStatusesRef = useRef<Map<string, string>>(new Map());

  const anyRunning = Boolean(state?.stages.some((s) => s.status === 'running'));

  // Live 100ms tick while ANY stage of this track executes (StageRunner pattern).
  useEffect(() => {
    if (!anyRunning) return undefined;
    const timer = window.setInterval(() => setTick((n) => n + 1), 100);
    return () => window.clearInterval(timer);
  }, [anyRunning]);

  // Default sub-tab: running stage → failed stage → first stage.
  const defaultStageId = useMemo(() => {
    if (!track) return undefined;
    const stages = state?.stages ?? [];
    return (
      stages.find((s) => s.status === 'running')?.id ??
      stages.find((s) => s.status === 'failed')?.id ??
      track.stages[0]?.id
    );
  }, [track, state]);

  const selectedStageId = (tool && selectedByTool[tool]) || defaultStageId;
  const selectedDef = track?.stages.find((s) => s.id === selectedStageId);
  const selectedRunStage = state?.stages.find((s) => s.id === selectedStageId);
  const selectedResult = state?.lastResults[selectedStageId ?? ''];

  const lines = useMemo(
    () => buildStageLines(selectedRunStage, selectedResult),
    [selectedRunStage, selectedResult],
  );

  const selectStage = useCallback((toolId: string, stageId: string) => {
    setSelectedByTool((prev) => ({ ...prev, [toolId]: stageId }));
    setHighlightLine(null);
  }, []);

  const scrollToLine = useCallback((index: number) => {
    const container = scrollRef.current;
    if (!container || index < 0) return;
    const target = container.querySelector<HTMLElement>(`[data-line="${index + 1}"]`);
    // jsdom (and some embedded webviews) lack scrollIntoView — degrade quietly.
    if (target && typeof target.scrollIntoView === 'function') {
      target.scrollIntoView({ block: 'start' });
    }
  }, []);

  // Failure auto-focus: switch to the failing stage tab + first error line.
  useEffect(() => {
    if (!state || !tool) return;
    const prev = prevStatusesRef.current;
    let failedKey: string | null = null;
    let failedStage: ToolRunStage | undefined;
    for (const stage of state.stages) {
      const key = `${tool}:${stage.id}`;
      const before = prev.get(key);
      if (stage.status === 'failed' && before !== 'failed') {
        failedKey = stage.id;
        failedStage = stage;
      }
      prev.set(key, stage.status);
    }
    if (!failedKey || !failedStage) return;
    setSelectedByTool((byTool) => ({ ...byTool, [tool]: failedKey as string }));
    const failedLines = buildStageLines(failedStage, state.lastResults[failedKey]);
    const errorIndex = findFirstErrorLine(failedLines);
    if (errorIndex >= 0) {
      setHighlightLine(errorIndex);
      // The pane may still be display:none when the dock sits on another
      // tab — scroll once the sub-tab paint lands.
      window.requestAnimationFrame(() => scrollToLine(errorIndex));
    }
  }, [state, tool, scrollToLine]);

  // Auto-follow the tail while running unless the operator scrolled up.
  useEffect(() => {
    const container = scrollRef.current;
    if (!container || !anyRunning || userScrolledUpRef.current) return;
    container.scrollTop = container.scrollHeight;
  }, [lines, anyRunning]);

  const handleScroll = useCallback(() => {
    const container = scrollRef.current;
    if (!container) return;
    const atBottom =
      container.scrollTop + container.clientHeight >= container.scrollHeight - 24;
    userScrolledUpRef.current = !atBottom;
  }, []);

  // #L<n> deep-links: parse on mount + every hashchange → scroll + highlight.
  useEffect(() => {
    const applyHash = () => {
      const match = HASH_LINE_RE.exec(window.location.hash);
      if (!match) return;
      const lineNumber = Number.parseInt(match[1], 10);
      if (!Number.isFinite(lineNumber) || lineNumber < 1) return;
      setHighlightLine(lineNumber - 1);
      scrollToLine(lineNumber - 1);
    };
    applyHash();
    window.addEventListener('hashchange', applyHash);
    return () => window.removeEventListener('hashchange', applyHash);
  }, [scrollToLine]);

  const copyLineLink = useCallback((lineNumber: number) => {
    const href = `${window.location.origin}${window.location.pathname}#L${lineNumber}`;
    try {
      if (navigator.clipboard?.writeText) {
        void navigator.clipboard.writeText(href).then(
          () => toast.success(`Copied link to line ${lineNumber}`),
          () => toast.error('Could not copy the line link'),
        );
        return;
      }
    } catch {
      // Clipboard unavailable (permissions/insecure context) — fall through.
    }
    toast.error('Could not copy the line link');
  }, []);

  if (!track) {
    return (
      <div
        className={`flex items-center gap-2 px-3 py-4 text-xs text-[var(--theme-statusbar-text)] ${className}`}
        data-testid="stage-log-pane-empty"
      >
        <TerminalSquare size={14} />
        No output yet.
      </div>
    );
  }

  const lockedNote =
    selectedDef?.availability === 'unavailable' ? selectedDef.availabilityNote : undefined;

  return (
    <div className={`flex flex-col h-full min-h-0 ${className}`} data-testid="stage-log-pane">
      {/* Per-stage sub-tabs */}
      <div
        className="flex items-center gap-1 shrink-0 overflow-x-auto pb-1"
        role="tablist"
        aria-label={`Stage logs for ${track.title}`}
      >
        {track.stages.map((def) => {
          const stageState = state?.stages.find((s) => s.id === def.id);
          const status = stageState?.status ?? 'idle';
          const active = def.id === selectedStageId;
          return (
            <button
              key={def.id}
              type="button"
              role="tab"
              aria-selected={active}
              data-testid={`stage-log-tab-${def.id}`}
              className={`px-2 py-0.5 text-[11px] font-semibold rounded transition-colors whitespace-nowrap ${
                status === 'failed'
                  ? 'text-red-500 dark:text-red-400'
                  : active
                  ? 'text-[var(--theme-ai)]'
                  : 'text-[var(--theme-statusbar-text)] hover:text-[var(--theme-tx)]'
              }`}
              style={active ? { background: 'var(--theme-ai-soft)' } : undefined}
              onClick={() => selectStage(track.tool, def.id)}
            >
              {def.label}
            </button>
          );
        })}
      </div>

      {/* Terminal body */}
      <div
        ref={scrollRef}
        onScroll={handleScroll}
        data-testid="stage-log-body"
        className="flex-1 min-h-0 overflow-auto rounded-md border font-mono text-[11px] leading-[1.6]"
        style={{
          background: 'var(--theme-editor-bg)',
          borderColor: 'var(--theme-dock-border)',
          color: 'var(--theme-tx)',
        }}
      >
        {lockedNote ? (
          <p className="px-3 py-3 text-[var(--theme-statusbar-text)]">{lockedNote}</p>
        ) : lines.length === 0 ? (
          <p className="px-3 py-3 text-[var(--theme-statusbar-text)]" data-testid="stage-log-no-output">
            No output yet{selectedDef ? ` for ${selectedDef.label}` : ''}.
          </p>
        ) : (
          <div className="py-1">
            {lines.map((line, index) => {
              const lineNumber = index + 1;
              const highlighted = highlightLine === index;
              return (
                <div
                  key={lineNumber}
                  id={`logline-${track.tool}-${selectedStageId}-${lineNumber}`}
                  data-line={lineNumber}
                  className={`group flex items-start gap-2 px-2 ${
                    highlighted ? 'bg-yellow-400/15 ring-1 ring-inset ring-yellow-400/40' : ''
                  }`}
                >
                  <span
                    aria-hidden="true"
                    className="shrink-0 w-8 pr-1 text-right select-none text-[var(--theme-statusbar-text)] opacity-60"
                  >
                    {lineNumber}
                  </span>
                  <span className="whitespace-pre-wrap break-all flex-1 min-w-0">{line || '\u00a0'}</span>
                  <button
                    type="button"
                    aria-label={`Copy link to line ${lineNumber}`}
                    title={`Copy link to line ${lineNumber}`}
                    onClick={() => copyLineLink(lineNumber)}
                    className="shrink-0 p-0.5 rounded opacity-0 group-hover:opacity-70 hover:!opacity-100 transition-opacity"
                  >
                    <Link2 size={11} />
                  </button>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
};

export default StageLogPane;
