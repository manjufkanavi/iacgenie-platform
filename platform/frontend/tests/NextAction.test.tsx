// SPDX-License-Identifier: MPL-2.0
/**
 * T4 — NextAction: the 4-state rendering matrix + the one-button rule
 * (exactly one affordance per selected directory, never two buttons,
 * never a button AND a note).
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { getPipeline } from '../constants/stagePipelines';
import type { TrackState } from '../ui/workspace/trackModel';
import NextAction from '../ui/workspace/NextAction';

const TOFU = getPipeline('opentofu');
const stageById = (id: string) => {
  const s = TOFU.find((x) => x.id === id);
  if (!s) throw new Error(`missing stage ${id}`);
  return s;
};

const ACTION: TrackState = { kind: 'action', stage: stageById('validate'), gate: false };
const GATE: TrackState = { kind: 'action', stage: stageById('apply'), gate: true };
const RUNNING: TrackState = { kind: 'running', stage: stageById('init') };
const WAITING: TrackState = { kind: 'waiting', stage: stageById('apply'), missing: ['tofu/ apply'] };
const DONE: TrackState = { kind: 'done' };

const ALL_TESTIDS = [
  'next-action-btn',
  'next-action-running',
  'next-action-waiting',
  'next-action-done',
] as const;

const renderOne = (state: TrackState, onAct = vi.fn()) => {
  render(<NextAction state={state} dirLabel="tofu/" onAct={onAct} stages={TOFU} />);
  return onAct;
};

describe('NextAction — 4-state rendering matrix', () => {
  it('action (non-gate): violet button with glyph tile, label and cmd subline', () => {
    renderOne(ACTION);
    const btn = screen.getByTestId('next-action-btn');
    expect(btn.getAttribute('data-gate')).toBe('false');
    expect(btn.textContent).toContain('Validate');
    expect(btn.textContent).toContain(stageById('validate').cmd);
    expect(btn.style.background).toBe('var(--theme-ai-soft)');
    expect(btn.style.border).toContain('solid');
  });

  it('gate: amber warn-bg, ⚡ glyph, "Approve & <label>" label', () => {
    renderOne(GATE);
    const btn = screen.getByTestId('next-action-btn');
    expect(btn.getAttribute('data-gate')).toBe('true');
    expect(btn.textContent).toContain('Approve & Apply');
    expect(btn.textContent).toContain('⚡');
    expect(btn.style.background).toBe('var(--theme-warn-bg)');
    expect(btn.style.color).toBe('var(--theme-warn)');
  });

  it('action button carries the violet hover glow class', () => {
    renderOne(ACTION);
    expect(screen.getByTestId('next-action-btn').className).toContain(
      'hover:shadow-[0_0_18px_var(--theme-glow)]'
    );
  });

  it('running: info-bg morph with spinner, "<Stage>…" label, cursor default', () => {
    renderOne(RUNNING);
    const el = screen.getByTestId('next-action-running');
    expect(el.textContent).toContain('Init…');
    expect(el.textContent).toContain(stageById('init').cmd);
    expect(el.style.background).toBe('var(--theme-info-bg)');
    expect(el.style.cursor).toBe('default');
    expect(el.querySelector('.animate-spin')).not.toBeNull();
  });

  it('waiting: dashed note names the stage, missing prereqs and target dir', () => {
    render(
      <NextAction
        state={{ kind: 'waiting', stage: stageById('apply'), missing: ['format', 'tofu/ apply'] }}
        dirLabel="ansible/"
        onAct={vi.fn()}
      />
    );
    const note = screen.getByTestId('next-action-waiting');
    expect(note.textContent).toContain('Apply');
    expect(note.textContent).toContain('waits for: format, tofu/ apply');
    expect(note.textContent).toContain('tofu/');
    expect(note.textContent).toContain('to continue the infra track');
    expect(note.style.border).toContain('dashed');
  });

  it('done: quiet complete line + mono step chain in theme-ok', () => {
    renderOne(DONE);
    const note = screen.getByTestId('next-action-done');
    expect(note.textContent).toContain('✓ tofu/ complete');
    const chain = screen.getByTestId('next-action-done-steps');
    expect(chain.textContent).toContain('format → init');
    expect(chain.textContent).toContain('apply');
    expect(chain.style.color).toBe('var(--theme-tx4)');
  });
});

describe('NextAction — interaction + one-button rule', () => {
  it('clicking the action button calls onAct with the offered stage', async () => {
    const onAct = renderOne(ACTION);
    await userEvent.click(screen.getByTestId('next-action-btn'));
    expect(onAct).toHaveBeenCalledTimes(1);
    expect(onAct.mock.calls[0][0].id).toBe('validate');
  });

  it.each([
    ['action', ACTION],
    ['gate', GATE],
    ['running', RUNNING],
    ['waiting', WAITING],
    ['done', DONE],
  ] as Array<[string, TrackState]>)(
    '%s state renders exactly ONE affordance, never two, never button+note',
    (_name, state) => {
      renderOne(state);
      const present = ALL_TESTIDS.filter((id) => screen.queryByTestId(id) !== null);
      expect(present).toHaveLength(1);
      // Hard guarantee: at most one clickable next-action button ever exists.
      expect(document.querySelectorAll('[data-testid="next-action-btn"]')).toHaveLength(
        state.kind === 'action' ? 1 : 0
      );
    }
  );
});
