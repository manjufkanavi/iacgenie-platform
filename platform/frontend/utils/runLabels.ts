// SPDX-License-Identifier: MPL-2.0
/**
 * Run labelling + list helpers — EVOLUTION-PLAN §5 U1.8.
 *
 * WHY THIS FILE EXISTS
 * --------------------
 * The Runs list used to show raw session ids and frontend-generated fallback
 * names built from `new Date().toLocaleDateString()`, which renders as
 * `Pipeline 12/9/2026` in an en-US locale — audit ticket P0-3 called that out
 * as unreadable ("Pipeline 09/12/2026"). Everything that turns a run record
 * into human-facing text lives here so the rule is written ONCE and covered by
 * `tests/RunLabels.test.ts`.
 *
 * RULES ENFORCED HERE
 *  • A run reads as "<subject> — <status> <DD Mon>", e.g. "S3 blog images — failed 09 Dec".
 *  • Subjects are capped at {@link RUN_LABEL_SUBJECT_LIMIT} characters.
 *  • Slash-separated dates never reach a label: {@link sanitizeIdDisplay} swaps
 *    "/" for "-" and collapses whitespace, so a stray locale date can never
 *    reintroduce the P0-3 shape.
 *  • Dates are stamped in UTC so the same instant produces the same label on
 *    every machine (no midnight-shift between contributors).
 */

/** Longest subject (prompt / project name) carried into a run label. */
export const RUN_LABEL_SUBJECT_LIMIT = 40;

const MONTH_ABBREVIATIONS = [
  'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
  'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
] as const;

/** Coarse buckets the Runs UI groups/filters by. Mirrors `PipelineStatus` vocabulary. */
export type RunBucket = 'running' | 'awaiting_human' | 'completed' | 'failed' | 'unknown';

/** Sort modes offered by the Runs toolbar (segmented control / dropdown). */
export type RunSortMode = 'newest' | 'oldest' | 'name' | 'status';

export const RUN_SORT_OPTIONS: ReadonlyArray<{ value: RunSortMode; label: string }> = [
  { value: 'newest', label: 'Newest first' },
  { value: 'oldest', label: 'Oldest first' },
  { value: 'name', label: 'Name A–Z' },
  { value: 'status', label: 'Status' },
];

export const DEFAULT_RUN_SORT_MODE: RunSortMode = 'newest';

/** Shape {@link formatRunLabel} understands. Every field is optional on purpose. */
export interface RunLabelSource {
  id?: string | null;
  name?: string | null;
  prompt?: string | null;
  projectName?: string | null;
  status?: string | null;
  created_at?: string | null;
  createdAt?: string | null;
  updated_at?: string | null;
  updatedAt?: string | null;
}

/** Parses an ISO-ish timestamp; returns null for junk instead of throwing. */
export function parseRunTimestamp(value: unknown): Date | null {
  if (value === null || value === undefined || value === '') return null;
  const candidate = value instanceof Date ? value : new Date(String(value));
  return Number.isNaN(candidate.getTime()) ? null : candidate;
}

/**
 * Strips the characters that made generated run labels unreadable (slashes and
 * ragged whitespace). Used for ANY id-derived display text.
 */
export function sanitizeIdDisplay(value: unknown): string {
  if (value === null || value === undefined) return '';
  return String(value)
    .replace(/\//g, '-')
    .replace(/\s+/g, ' ')
    .trim();
}

/** "09 Dec" — UTC-stamped, deterministic, slash-free. Empty string when unparsable. */
export function formatRunDateStamp(value: unknown): string {
  const date = parseRunTimestamp(value);
  if (!date) return '';
  const day = String(date.getUTCDate()).padStart(2, '0');
  return `${day} ${MONTH_ABBREVIATIONS[date.getUTCMonth()]}`;
}

/**
 * "4m ago" / "2h ago" / "3d ago" relative stamp for list columns. Falls back to
 * the deterministic "DD Mon" stamp beyond a week; future or unparsable dates
 * degrade to "just now" / empty string rather than throwing.
 */
export function formatRelativeTimestamp(value: unknown, now: Date = new Date()): string {
  const date = parseRunTimestamp(value);
  if (!date) return '';
  const deltaMs = now.getTime() - date.getTime();
  if (deltaMs <= 0) return 'just now';
  const minutes = Math.floor(deltaMs / 60_000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d ago`;
  return formatRunDateStamp(date);
}

/** Absolute stamp for hover titles — ISO-ish, UTC, no milliseconds. */
export function formatAbsoluteTimestamp(value: unknown): string {
  const date = parseRunTimestamp(value);
  if (!date) return '';
  return date.toISOString().replace('T', ' ').replace(/\.\d{3}Z$/, ' UTC');
}

/** Lower-cased, separator-normalised status word used inside a label. */
export function formatRunStatusWord(status: unknown): string {
  if (status === null || status === undefined || status === '') return '';
  return String(status)
    .replace(/[_-]+/g, ' ')
    .trim()
    .toLowerCase();
}

/** Human sentence-form of a backend status enum, for badges and rows. */
export function humanizeRunStatus(status: unknown): string {
  const raw = String(status ?? '').trim();
  if (!raw) return '';
  const key = raw.toUpperCase().replace(/[\s-]+/g, '_');
  switch (key) {
    case 'HUMAN_REVIEW': return 'Awaiting review';
    case 'RUNNING': case 'IN_PROGRESS': return 'Running';
    case 'COMPLETED': case 'SUCCESS': return 'Completed';
    case 'FAILED': return 'Failed';
    case 'QUEUED': case 'PENDING': return 'Queued';
    default: {
      const word = formatRunStatusWord(raw);
      return word.charAt(0).toUpperCase() + word.slice(1);
    }
  }
}

function truncateSubject(subject: string): string {
  const collapsed = subject.replace(/\s+/g, ' ').trim();
  if (collapsed.length <= RUN_LABEL_SUBJECT_LIMIT) return collapsed;
  return `${collapsed.slice(0, RUN_LABEL_SUBJECT_LIMIT).replace(/\s+$/u, '')}…`;
}

/** Display cap for prompts in dense tables (word-boundary safe). */
export const PROMPT_DISPLAY_LIMIT = 48;

/** Truncate at a word boundary <= limit chars; ellipsis marks the cut. */
export function truncateAtWordBoundary(value: unknown, limit = PROMPT_DISPLAY_LIMIT): string {
  const collapsed = String(value ?? '').replace(/\s+/g, ' ').trim();
  if (collapsed.length <= limit) return collapsed;
  const head = collapsed.slice(0, limit);
  const lastSpace = head.lastIndexOf(' ');
  return `${lastSpace > 0 ? head.slice(0, lastSpace) : head}…`;
}

/**
 * Builds the human label for a run.
 *
 * Object form:  `formatRunLabel({ prompt, status, created_at })`
 * Positional form (handy in tests): `formatRunLabel('S3 blog images', 'failed', isoDate)`
 */
export function formatRunLabel(
  subjectOrRun: RunLabelSource | string | null | undefined,
  status?: string | null,
  date?: string | Date | null,
): string {
  const run: RunLabelSource =
    typeof subjectOrRun === 'string' || subjectOrRun === null || subjectOrRun === undefined
      ? {}
      : subjectOrRun;

  const effectiveStatus = status ?? run.status ?? null;
  const effectiveDate = date ?? run.created_at ?? run.createdAt ?? null;

  const rawSubject =
    (typeof subjectOrRun === 'string' ? subjectOrRun : '') ||
    run.prompt ||
    run.name ||
    run.projectName ||
    run.id ||
    '';

  const subject = truncateSubject(sanitizeIdDisplay(rawSubject));
  const statusWord = formatRunStatusWord(effectiveStatus);
  const stamp = formatRunDateStamp(effectiveDate);

  const fragments: string[] = [];
  if (subject) fragments.push(subject);
  if (statusWord) fragments.push(statusWord);
  if (stamp) fragments.push(stamp);
  if (fragments.length === 0) return 'Unnamed run';

  // Subject carries the sentence; status + date ride along behind an em dash.
  if (fragments.length === 1) return fragments[0];
  return `${fragments[0]} — ${fragments.slice(1).join(' ')}`;
}

/** Timestamp used for sorting — creation wins, update is the fallback. */
export function runTimestamp(run: RunLabelSource): number {
  const created = parseRunTimestamp(run.created_at ?? run.createdAt);
  if (created) return created.getTime();
  const updated = parseRunTimestamp(run.updated_at ?? run.updatedAt);
  return updated ? updated.getTime() : 0;
}

/** Display name of a run (never the raw slashed date). */
export function runDisplayName(run: RunLabelSource): string {
  return sanitizeIdDisplay(run.name || run.prompt || run.id || '');
}

const BUCKET_ORDER: Record<RunBucket, number> = {
  failed: 0,
  awaiting_human: 1,
  running: 2,
  completed: 3,
  unknown: 4,
};

/**
 * Maps a backend `SessionState` (CREATED / CODING / … / HUMAN_REVIEW) onto the
 * coarse buckets the Runs UI offers. Unknown values degrade to `unknown`
 * rather than being dropped.
 */
export function bucketFromRunStatus(rawStatus: unknown): RunBucket {
  const normalised = String(rawStatus ?? '').trim().toUpperCase();
  if (!normalised) return 'unknown';

  if (['FAILED', 'ERROR'].includes(normalised)) return 'failed';
  if (['COMPLETED', 'SUCCESS', 'DONE'].includes(normalised)) return 'completed';
  if (['HUMAN_REVIEW', 'CLARIFY', 'ESCALATE', 'PAUSED', 'AWAITING_INPUT'].includes(normalised)) {
    return 'awaiting_human';
  }
  if ([
    'CREATED', 'CODING', 'VALIDATING', 'PLANNING', 'APPLYING',
    'TESTING', 'GIT_PUSH', 'CI_TRIGGER', 'CI_MONITOR', 'RUNNING', 'QUEUED',
  ].includes(normalised)) {
    return 'running';
  }
  return 'unknown';
}

/** Chip colour/class helper shared by the Runs table and the review queue. */
export function runBucketChipClass(bucket: RunBucket): string {
  switch (bucket) {
    case 'failed':
      return 'bg-red-100 text-red-800 dark:bg-red-900/30 dark:text-red-300';
    case 'awaiting_human':
      return 'bg-amber-100 text-amber-800 dark:bg-amber-900/30 dark:text-amber-300';
    case 'running':
      return 'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/30 dark:text-emerald-300';
    case 'completed':
      return 'bg-blue-100 text-blue-800 dark:bg-blue-900/30 dark:text-blue-300';
    default:
      return 'bg-slate-100 text-slate-700 dark:bg-slate-700/50 dark:text-slate-300';
  }
}

/** Case-insensitive substring match over the searchable surface of a run. */
export function matchesRunQuery(run: RunLabelSource, query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) return true;

  const created = parseRunTimestamp(run.created_at ?? run.createdAt);
  const haystack = [
    run.id,
    run.name,
    run.prompt,
    run.projectName,
    run.status,
    bucketFromRunStatus(run.status),
    created ? created.toISOString() : '',
    created ? formatRunDateStamp(created) : '',
  ]
    .filter((part): part is string => typeof part === 'string' && part.length > 0)
    .join(' ')
    .toLowerCase();

  return haystack.includes(needle);
}

/** Stable comparator used by the Runs sort control. */
export function compareRuns(a: RunLabelSource, b: RunLabelSource, mode: RunSortMode): number {
  switch (mode) {
    case 'oldest':
      return runTimestamp(a) - runTimestamp(b);
    case 'name':
      return runDisplayName(a).localeCompare(runDisplayName(b));
    case 'status': {
      const rankDelta = BUCKET_ORDER[bucketFromRunStatus(a.status)] - BUCKET_ORDER[bucketFromRunStatus(b.status)];
      if (rankDelta !== 0) return rankDelta;
      return runTimestamp(b) - runTimestamp(a);
    }
    case 'newest':
    default:
      return runTimestamp(b) - runTimestamp(a);
  }
}

/** Applies search + sort to an already-loaded page of runs (client side, by design). */
export function filterAndSortRuns<T extends RunLabelSource>(
  runs: readonly T[],
  options: { query?: string; sort?: RunSortMode; bucket?: RunBucket | null } = {},
): T[] {
  const { query = '', sort = DEFAULT_RUN_SORT_MODE, bucket = null } = options;
  return runs
    .filter((run) => matchesRunQuery(run, query))
    .filter((run) => (bucket ? bucketFromRunStatus(run.status) === bucket : true))
    .slice()
    .sort((a, b) => compareRuns(a, b, sort));
}

/** Canonical detail route for a run (see App.tsx `/pipelines/:id`). */
export function runDetailPath(runId: string | null | undefined): string {
  const safeId = sanitizeIdDisplay(runId ?? '');
  return safeId ? `/pipelines/${encodeURIComponent(safeId)}` : '/pipelines';
}
