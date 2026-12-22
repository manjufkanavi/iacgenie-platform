// SPDX-License-Identifier: MPL-2.0
/**
 * T4 — sketch 13 `.bottom` scoped pipeline panel (card T4): pipe-head with
 * scope + progress, the ONE-button actions row (NextAction) with a
 * right-aligned scope hint, and the tagged console below. Directories without
 * a pipeline track (trackNull) get a quiet line and ZERO buttons.
 * Unwired until T5.
 */
import type { StageDef } from '../../constants/stagePipelines';
import type { TrackState } from './trackModel';
import NextAction from './NextAction';
import TrackConsole, { type ConsoleLine } from './TrackConsole';

export interface ScopedPipelinePanelProps {
  /** Selected directory label, canonical form with trailing slash ('tofu/'). */
  dirLabel: string;
  /** Succeeded vs total stages of the selected directory's track. */
  progress: { done: number; total: number };
  /** Derived track state for the selected directory. */
  state: TrackState;
  /** NextAction act callback — parent decides run vs gate modal. */
  onAct: (stage: StageDef) => void;
  /** Tagged console lines for this scope. */
  consoleLines: ConsoleLine[];
  /** Directory has no pipeline track → quiet state, zero buttons. */
  trackNull?: boolean;
  /** Full stage list of the track — forwarded to NextAction's done chain. */
  stages?: StageDef[];
}

const MONO = 'ui-monospace, Menlo, monospace';

const HINT_GATE = 'approval required — nothing runs without you';
const HINT_DEFAULT = 'one button per directory — select another folder to work on its track';

export default function ScopedPipelinePanel({
  dirLabel,
  progress,
  state,
  onAct,
  consoleLines,
  trackNull = false,
  stages,
}: ScopedPipelinePanelProps) {
  const isGate = state.kind === 'action' && state.gate;

  return (
    <div
      data-testid="scoped-pipeline-panel"
      className="flex flex-col min-h-0"
      style={{ background: 'var(--theme-panel)', borderTop: '1px solid var(--theme-line)' }}
    >
      {/* --- pipe-head: scope + progress ---------------------------------- */}
      <div
        className="flex items-center gap-[10px] h-9 px-[14px]"
        style={{ borderBottom: '1px solid var(--theme-line)' }}
      >
        <span
          data-testid="pipe-scope"
          className="uppercase text-[9.5px] font-bold"
          style={{ letterSpacing: '0.14em', color: 'var(--theme-tx4)' }}
        >
          PIPELINE {'·'} <b style={{ color: 'var(--theme-tx2)' }}>{dirLabel}</b>
        </span>
        {!trackNull && (
          <span
            data-testid="pipe-progress"
            className="ml-auto text-[10px]"
            style={{ fontFamily: MONO, color: 'var(--theme-tx4)' }}
          >
            {progress.done} / {progress.total} stages
          </span>
        )}
      </div>

      {trackNull ? (
        <div
          data-testid="pipe-null-note"
          className="py-3 px-4 text-[11px]"
          style={{ color: 'var(--theme-tx4)' }}
        >
          no pipeline track for this directory
        </div>
      ) : (
        <>
          {/* --- actions row: exactly one affordance + scope hint ---------- */}
          <div className="flex items-center gap-3 pt-[13px] pb-[9px] px-4">
            <NextAction state={state} dirLabel={dirLabel} onAct={onAct} stages={stages} />
            <div
              data-testid="scope-hint"
              className="ml-auto text-right text-[10px] max-w-[340px]"
              style={{ color: 'var(--theme-tx4)', lineHeight: 1.5 }}
            >
              {isGate ? HINT_GATE : HINT_DEFAULT}
            </div>
          </div>

          {/* --- tagged console ------------------------------------------- */}
          <TrackConsole lines={consoleLines} />
        </>
      )}
    </div>
  );
}
