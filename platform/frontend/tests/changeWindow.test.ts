// SPDX-License-Identifier: MPL-2.0
/**
 * Change-window semantics (F7.8/F7.11) pinned as pure-function tests.
 *
 * Every Date here is built in LOCAL time (`new Date(y, m, d, hh, mm)`) so
 * `getDay()`/`getHours()` agree with the "HH:MM" rule strings on any host
 * timezone — the evaluator compares against the injected clock by design.
 *
 * January 2024 anchors: Sun 7 · Mon 8 · Tue 9 · Wed 10 · Thu 11 · Fri 12 · Sat 13.
 */
import { describe, expect, it } from 'vitest';

import { evaluateChangeWindow } from '../pipeline/changeWindow';
import type { ChangeWindowRule } from '../services/remediationService';

const at = (dayOfMonth: number, hours: number, minutes = 0): Date =>
  new Date(2024, 0, dayOfMonth, hours, minutes);

const SUN = at(7, 12);
const MON_10 = at(8, 10);
const WED_10 = at(10, 10);
const THU_23 = at(11, 23);
const FRI_23 = at(12, 23);
const SAT_01 = at(13, 1);
const SAT_03 = at(13, 3);

const BUSINESS_HOURS: ChangeWindowRule[] = [{ days: [1, 2, 3, 4, 5], start: '09:00', end: '17:00' }];
const OVERNIGHT: ChangeWindowRule[] = [{ days: [5], start: '22:00', end: '02:00' }];

describe('evaluateChangeWindow', () => {
  it('matches a same-day window and reports it as configured', () => {
    expect(evaluateChangeWindow(MON_10, BUSINESS_HOURS)).toEqual({
      configured: true,
      inWindow: true,
      label: 'Inside change window.',
    });
  });

  it('treats the window end as exclusive', () => {
    const evaluation = evaluateChangeWindow(at(8, 17), BUSINESS_HOURS);
    expect(evaluation.inWindow).toBe(false);
    expect(evaluation.label).toBe('Outside change window — requires emergency approver.');
  });

  it('refuses a moment claimed by no rule', () => {
    const evaluation = evaluateChangeWindow(WED_10, [{ days: [1], start: '09:00', end: '17:00' }]);
    expect(evaluation).toEqual({
      configured: true,
      inWindow: false,
      label: 'Outside change window — requires emergency approver.',
    });
  });

  it('covers BOTH legs of a midnight-crossing window', () => {
    // Tonight's leg: Friday is listed and the clock is past 22:00.
    expect(evaluateChangeWindow(FRI_23, OVERNIGHT).inWindow).toBe(true);
    // Tomorrow's early leg: SATURDAY 01:00 still belongs to FRIDAY's window.
    expect(evaluateChangeWindow(SAT_01, OVERNIGHT).inWindow).toBe(true);
    // Past the far edge the window is gone.
    expect(evaluateChangeWindow(SAT_03, OVERNIGHT).inWindow).toBe(false);
    // Thursday night is not covered at all.
    expect(evaluateChangeWindow(THU_23, OVERNIGHT).inWindow).toBe(false);
  });

  it('reports no restriction when nothing is configured', () => {
    const unrestricted = {
      configured: false,
      inWindow: true,
      label: 'No change-window restrictions configured.',
    };
    expect(evaluateChangeWindow(SUN, null)).toEqual(unrestricted);
    expect(evaluateChangeWindow(SUN, undefined)).toEqual(unrestricted);
    expect(evaluateChangeWindow(SUN, [])).toEqual(unrestricted);
  });

  it('ignores a rule whose clock is not a clock at all', () => {
    const garbage: ChangeWindowRule[] = [{ days: [1, 2, 3], start: '25:99', end: 'oops' }];
    expect(evaluateChangeWindow(MON_10, garbage)).toEqual({
      configured: false,
      inWindow: true,
      label: 'No change-window restrictions configured.',
    });
  });

  it('lets ANY single rule grant the window (allow-list OR)', () => {
    const mixed: ChangeWindowRule[] = [
      { days: [6], start: '00:00', end: '06:00' },
      { days: [1], start: '09:00', end: '17:00' },
    ];
    expect(evaluateChangeWindow(MON_10, mixed).inWindow).toBe(true);
    expect(evaluateChangeWindow(at(13, 2), mixed).inWindow).toBe(true);
    expect(evaluateChangeWindow(at(13, 9), mixed).inWindow).toBe(false);
  });

  it('keeps timezone metadata display-only', () => {
    const withTz: ChangeWindowRule[] = [
      { days: [1], start: '09:00', end: '17:00', timezone: 'Pacific/Auckland' },
    ];
    expect(evaluateChangeWindow(MON_10, withTz)).toEqual(evaluateChangeWindow(MON_10, [
      { days: [1], start: '09:00', end: '17:00' },
    ]));
  });

  it('drops malformed day lists instead of crashing', () => {
    const broken = [
      { days: 'weekday' as unknown as number[], start: '09:00', end: '17:00' },
      { days: [9, -1], start: '09:00', end: '17:00' },
    ];
    expect(evaluateChangeWindow(MON_10, broken)).toEqual({
      configured: false,
      inWindow: true,
      label: 'No change-window restrictions configured.',
    });
  });
});
