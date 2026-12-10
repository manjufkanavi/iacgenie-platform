// SPDX-License-Identifier: MPL-2.0
/**
 * Human-review queue helpers — EVOLUTION-PLAN §5 U1.9.
 *
 * Kept framework-free (pure functions) so the SLA arithmetic and the
 * "what counts as awaiting a human?" question can be unit-tested without
 * mounting React. See `tests/HumanReviewHonesty.test.tsx`.
 */

/** A reviewer who has not answered for this long trips the SLA chip. */
export const REVIEW_SLA_THRESHOLD_HOURS = 24;

/** Millisecond form of {@link REVIEW_SLA_THRESHOLD_HOURS} (exported for tests). */
export const REVIEW_SLA_THRESHOLD_MS = REVIEW_SLA_THRESHOLD_HOURS * 60 * 60 * 1000;

/**
 * Workflow-engine session states that mean "a human owes an answer".
 * Mirrors `SessionState` in the backend (`modules/workflow_engine/state_machine.py`).
 */
export const AWAITING_HUMAN_SESSION_STATUSES: readonly string[] = [
  'HUMAN_REVIEW',
  'CLARIFY',
  'ESCALATE',
];

/** True when a raw session status belongs in the review queue. */
export function isAwaitingHumanReview(status: unknown): boolean {
  const normalised = String(status ?? '').trim().toUpperCase();
  return AWAITING_HUMAN_SESSION_STATUSES.includes(normalised);
}

function parseTimestamp(value: unknown): Date | null {
  if (value === null || value === undefined || value === '') return null;
  const candidate = value instanceof Date ? value : new Date(String(value));
  return Number.isNaN(candidate.getTime()) ? null : candidate;
}

/** Age in milliseconds, clamped at zero for clock-skew safety. */
export function waitingMillis(createdAt: unknown, nowMs: number = Date.now()): number | null {
  const created = parseTimestamp(createdAt);
  if (!created) return null;
  return Math.max(0, nowMs - created.getTime());
}

/**
 * Compact human age: "48m", "2h 14m", "1d 3h". Returns null when the timestamp
 * is missing/unparsable so callers can hide the timer instead of inventing one.
 */
export function formatWaitingAge(createdAt: unknown, nowMs: number = Date.now()): string | null {
  const millis = waitingMillis(createdAt, nowMs);
  if (millis === null) return null;

  const totalMinutes = Math.floor(millis / 60000);
  if (totalMinutes < 1) return 'moments';
  if (totalMinutes < 60) return `${totalMinutes}m`;

  const totalHours = Math.floor(totalMinutes / 60);
  if (totalHours < 24) return `${totalHours}h ${totalMinutes % 60}m`;

  const days = Math.floor(totalHours / 24);
  return `${days}d ${totalHours % 24}h`;
}

/** True once a review has been sitting longer than {@link REVIEW_SLA_THRESHOLD_HOURS}. */
export function isPastReviewSla(createdAt: unknown, nowMs: number = Date.now()): boolean {
  const millis = waitingMillis(createdAt, nowMs);
  if (millis === null) return false;
  return millis > REVIEW_SLA_THRESHOLD_MS;
}
