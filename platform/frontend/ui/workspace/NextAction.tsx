// SPDX-License-Identifier: MPL-2.0
/**
 * T4 — sketch 13 `.next-btn` / `.wait-note` / `.done-note` (card T4): exactly
 * ONE affordance per selected directory, projected from the four TrackState
 * kinds. All glyphs/labels/cmds come from the catalog via StageDef props —
 * no stage data is re-declared here. Colors come ONLY from theme tokens
 * (styles/theme.css). No entrance animations are added (prefers-reduced-motion
 * safe by construction); the running spinner reuses the Tailwind animate-spin
 * border trick from ui/ide/Runbar.tsx — no new keyframes.
 */
import type { CSSProperties } from 'react';
import type { StageDef } from '../../constants/stagePipelines';
import type { TrackState } from './trackModel';
import { DIR_FOR_TRACK } from './trackModel';

export interface NextActionProps {
  /** Derived track state for the SELECTED directory (ui/workspace/trackModel). */
  state: TrackState;
  /** Selected directory label, canonical form with trailing slash ('tofu/'). */
  dirLabel: string;
  /** Invoked with the stage the button offers — parent decides run vs gate modal. */
  onAct: (stage: StageDef) => void;
  /**
   * Full stage list of the track — used ONLY by the done-state step chain
   * ('format → init → … → apply'). Omitted → chain omitted.
   */
  stages?: StageDef[];
}

const MONO = 'ui-monospace, Menlo, monospace';

/** Hover glow token — same class for action + gate buttons (sketch .next-btn:hover). */
const GLOW_HOVER = 'hover:shadow-[0_0_18px_var(--theme-glow)] hover:-translate-y-px';

/** Shared shell for the two button variants (sketch .next-btn geometry). */
const BTN_BASE = 'flex items-center gap-[11px] py-[9px] px-[18px] rounded-[10px] text-[13px] font-bold';

/** Cmd subline under the label (sketch .nb-cmd). */
const CMD_SUBLINE: CSSProperties = {
  display: 'block',
  fontSize: 9.5,
  fontWeight: 400,
  color: 'var(--theme-tx3)',
  fontFamily: MONO,
  marginTop: 1,
  textAlign: 'left',
};

function GlyphTile({ glyph }: { glyph: string }) {
  return (
    <span
      aria-hidden
      className="grid place-items-center w-6 h-6 rounded-[7px] shrink-0"
      style={{ background: 'var(--theme-bg)', fontFamily: MONO, fontSize: 11 }}
    >
      {glyph}
    </span>
  );
}

export default function NextAction({ state, dirLabel, onAct, stages }: NextActionProps) {
  switch (state.kind) {
    case 'action': {
      const { stage, gate } = state;
      return (
        <button
          type="button"
          data-testid="next-action-btn"
          data-gate={gate ? 'true' : 'false'}
          onClick={() => onAct(stage)}
          className={`${BTN_BASE} cursor-pointer transition-all ${GLOW_HOVER}`}
          style={{
            color: gate ? 'var(--theme-warn)' : 'var(--theme-ai)',
            background: gate ? 'var(--theme-warn-bg)' : 'var(--theme-ai-soft)',
            border: `1px solid ${gate ? 'rgba(251,191,36,0.55)' : 'rgba(167,139,250,0.45)'}`,
          }}
        >
          <GlyphTile glyph={gate ? '⚡' : stage.glyph} />
          <span>
            <span className="block">
              {gate ? 'Approve & ' : ''}
              {stage.label}
            </span>
            <span style={CMD_SUBLINE}>{stage.cmd}</span>
          </span>
        </button>
      );
    }

    case 'running': {
      const { stage } = state;
      return (
        <button
          type="button"
          disabled
          data-testid="next-action-running"
          className={BTN_BASE}
          style={{
            color: 'var(--theme-info)',
            background: 'var(--theme-info-bg)',
            border: '1px solid rgba(96,165,250,0.5)',
            cursor: 'default',
          }}
        >
          {/* Spinner — Runbar.tsx border trick, no new keyframes; motion-safe. */}
          <span
            aria-hidden
            className="inline-block w-[13px] h-[13px] rounded-full animate-spin motion-reduce:animate-none shrink-0"
            style={{ border: '2px solid var(--theme-info)', borderTopColor: 'transparent' }}
          />
          <span>
            <span className="block">
              {stage.label}
              {'…'}
            </span>
            <span style={CMD_SUBLINE}>{stage.cmd}</span>
          </span>
        </button>
      );
    }

    case 'waiting': {
      const { stage, missing } = state;
      return (
        <div
          data-testid="next-action-waiting"
          className="flex items-center gap-[9px] py-2 px-[14px] rounded-[10px] text-[11px]"
          style={{ color: 'var(--theme-tx3)', border: '1px dashed var(--theme-line2)' }}
        >
          {/* Hollow warn dot (sketch .w-dot). */}
          <span
            aria-hidden
            className="w-[7px] h-[7px] rounded-full shrink-0"
            style={{ border: '1.5px solid var(--theme-warn)' }}
          />
          <span>
            <b style={{ color: 'var(--theme-tx2)', fontWeight: 600 }}>{stage.label}</b>{' '}
            waits for: {missing.join(', ')} — select{' '}
            <b style={{ color: 'var(--theme-tx2)', fontWeight: 600 }}>{DIR_FOR_TRACK.opentofu}</b>{' '}
            to continue the infra track
          </span>
        </div>
      );
    }

    case 'done': {
      const chain = stages?.map((s) => s.label.toLowerCase()).join(' → ');
      return (
        <div
          data-testid="next-action-done"
          className="flex items-center gap-[9px] py-0.5 px-0.5 text-[11px]"
          style={{ color: 'var(--theme-ok)' }}
        >
          <span>
            {'✓'} {dirLabel} complete
          </span>
          {chain ? (
            <span
              data-testid="next-action-done-steps"
              className="font-mono text-[10.5px]"
              style={{ color: 'var(--theme-tx4)' }}
            >
              <b style={{ color: 'var(--theme-ok)', fontWeight: 600 }}>{chain}</b>
            </span>
          ) : null}
        </div>
      );
    }
  }
}
