// SPDX-License-Identifier: MPL-2.0
/**
 * Change-window evaluation for remediation proposals (EVOLUTION-PLAN §F7.8).
 *
 * WHY THIS EXISTS AS A PURE FUNCTION: the approval button's enabled state depends
 * on "are we inside an allowed change window RIGHT NOW", and that predicate must
 * be provable without a browser, a clock or a network. Wall-clock-dependent
 * approval logic is how teams accidentally ship "sometimes you can approve".
 *
 * SEMANTICS (deliberately narrow):
 *   • Rules are POSITIVE ALLOW-LISTS. Approval is permitted only when at least
 *     one rule claims the moment; absence of a rule claiming it means "outside".
 *   • A rule matches when `now.getDay()` (0 = Sunday … 6 = Saturday) is listed in
 *     `days` AND the local HH:MM sits in the half-open span [start, end).
 *   • `end <= start` describes a window that CROSSES MIDNIGHT (22:00 → 02:00).
 *     Such a rule therefore has two halves: tonight's leg (today listed, time
 *     >= start) and tomorrow's early leg (YESTERDAY listed, time < end). Checking
 *     only today's day-number would silently drop the small-hours half.
 *   • Malformed input never grants access and never crashes: unparsable clocks,
 *     non-array day lists and out-of-range day numbers make THAT RULE be ignored.
 *     If nothing survives parsing there is simply nothing restricting anything,
 *     which is reported as `configured: false` (and treated as "no restriction").
 *   • `timezone` on a rule is DISPLAY-ONLY metadata. Comparisons always use the
 *     injected `now`, so tests freeze time instead of trusting the host TZ.
 */
import type { ChangeWindowRule } from '../services/remediationService';

export interface WindowEvaluation {
  /** False when the project carries no usable rule at all (unrestricted). */
  configured: boolean;
  /** Does `now` fall inside at least one allow-listed window? */
  inWindow: boolean;
  /** Single source of truth for the copy shown in the card/banner/hint. */
  label: string;
}

export const WINDOW_UNCONFIGURED_LABEL = 'No change-window restrictions configured.';
export const WINDOW_INSIDE_LABEL = 'Inside change window.';
export const WINDOW_OUTSIDE_LABEL = 'Outside change window — requires emergency approver.';

const CLOCK = /^(\d{1,2}):(\d{1,2})$/;

/** Minutes since local midnight, or null when the string is not a real clock time. */
function parseMinutesOfDay(value: unknown): number | null {
  if (typeof value !== 'string') return null;
  const match = CLOCK.exec(value.trim());
  if (!match) return null;
  const hours = Number(match[1]);
  const minutes = Number(match[2]);
  // "25:99" parses numerically but is not a time — refuse it rather than guess.
  if (hours > 23 || minutes > 59) return null;
  return hours * 60 + minutes;
}

/** Day numbers a rule can actually claim (0-6); junk entries are dropped. */
function parseDays(value: unknown): number[] {
  if (!Array.isArray(value)) return [];
  return value.filter(
    (day): day is number => typeof day === 'number' && Number.isInteger(day) && day >= 0 && day <= 6
  );
}

interface UsableRule {
  days: number[];
  start: number;
  end: number;
  /** end <= start ⇒ the span wraps past midnight into the next calendar day. */
  crossesMidnight: boolean;
}

function toUsableRule(rule: ChangeWindowRule | null | undefined): UsableRule | null {
  if (!rule || typeof rule !== 'object') return null;
  const start = parseMinutesOfDay(rule.start);
  const end = parseMinutesOfDay(rule.end);
  const days = parseDays(rule.days);
  if (start === null || end === null || days.length === 0) return null;
  return { days, start, end, crossesMidnight: end <= start };
}

/** Rules worth honouring; everything malformed is filtered out (and thus ignored). */
function usableRules(rules: ChangeWindowRule[] | null | undefined): UsableRule[] {
  if (!Array.isArray(rules)) return [];
  return rules
    .map(toUsableRule)
    .filter((rule): rule is UsableRule => rule !== null);
}

function matches(rule: UsableRule, minutes: number, day: number, yesterday: number): boolean {
  const claimsToday = rule.days.indexOf(day) >= 0;
  const claimsYesterday = rule.days.indexOf(yesterday) >= 0;

  if (claimsToday) {
    if (!rule.crossesMidnight) {
      // Half-open [start, end): ending exactly at `end` is already outside.
      if (minutes >= rule.start && minutes < rule.end) return true;
    } else if (minutes >= rule.start) {
      // Tonight's leg of a midnight-spanning window.
      return true;
    }
  }

  // Yesterday's leg: the early hours AFTER midnight still belong to yesterday's
  // window, e.g. Fri 22:00 → Sat 02:00 must cover Sat 01:30.
  if (rule.crossesMidnight && claimsYesterday && minutes < rule.end) return true;

  return false;
}

/**
 * Evaluate `rules` against an injected clock. Injectable `now` is the whole point:
 * the card freezes it in tests and the production caller passes the current time.
 */
export function evaluateChangeWindow(
  now: Date,
  rules: ChangeWindowRule[] | null | undefined
): WindowEvaluation {
  const usable = usableRules(rules);
  if (usable.length === 0) {
    return { configured: false, inWindow: true, label: WINDOW_UNCONFIGURED_LABEL };
  }

  const minutes = now.getHours() * 60 + now.getMinutes();
  const day = now.getDay();
  const yesterday = (day + 6) % 7;

  const inWindow = usable.some((rule) => matches(rule, minutes, day, yesterday));
  return inWindow
    ? { configured: true, inWindow: true, label: WINDOW_INSIDE_LABEL }
    : { configured: true, inWindow: false, label: WINDOW_OUTSIDE_LABEL };
}

export default evaluateChangeWindow;
