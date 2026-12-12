// SPDX-License-Identifier: MPL-2.0
/**
 * U1.8 — run labelling is a PURE function, so it gets pure tests.
 * Contract: "<first 40 chars of prompt/name> — <status> <DD Mon>", never a slash.
 */
import { describe, expect, it } from 'vitest';
import {
  RUN_LABEL_SUBJECT_LIMIT,
  bucketFromRunStatus,
  compareRuns,
  filterAndSortRuns,
  formatRunDateStamp,
  formatRunLabel,
  humanizeRunStatus,
  matchesRunQuery,
  runDetailPath,
  sanitizeIdDisplay,
  truncateAtWordBoundary,
} from '../utils/runLabels';

describe('formatRunLabel', () => {
  it('reads as "<subject> — <status> <DD Mon>"', () => {
    expect(formatRunLabel('S3 blog images', 'failed', '2026-12-09T10:15:00Z'))
      .toBe('S3 blog images — failed 09 Dec');
  });

  it('accepts a run object and prefers prompt over name over id', () => {
    expect(formatRunLabel({
      id: 'sess-42',
      name: 'blog-stack',
      prompt: 'Ship an S3 bucket for blog images',
      status: 'COMPLETED',
      created_at: '2026-01-02T23:59:59Z',
    })).toBe('Ship an S3 bucket for blog images — completed 02 Jan');

    expect(formatRunLabel({ id: 'sess-42', name: 'blog-stack', status: 'failed', created_at: '2026-03-09T00:00:00Z' }))
      .toBe('blog-stack — failed 09 Mar');

    expect(formatRunLabel({ id: 'sess-42', status: 'running', createdAt: '2026-07-21T08:00:00Z' }))
      .toBe('sess-42 — running 21 Jul');
  });

  it('never emits a slash (audit P0-3)', () => {
    const label = formatRunLabel('Daily 12/9/2026 backup stack', 'FAILED', '2026-12-09T10:00:00Z');
    expect(label).not.toContain('/');
    expect(label).toContain('failed');
  });

  it('lower-cases and de-slugs shouted statuses', () => {
    expect(formatRunLabel('topic', 'HUMAN_REVIEW', '2026-12-09T10:00:00Z'))
      .toBe('topic — human review 09 Dec');
  });

  it('truncates long subjects at 40 characters with an ellipsis', () => {
    const longPrompt = 'A'.repeat(80);
    const label = formatRunLabel(longPrompt, 'failed', '2026-12-09T10:00:00Z');
    expect(label).toContain('…');
    expect(label.startsWith('A'.repeat(RUN_LABEL_SUBJECT_LIMIT))).toBe(true);
    expect(label.length).toBeLessThanOrEqual(RUN_LABEL_SUBJECT_LIMIT + 1 + ' — failed 09 Dec'.length);
  });

  it('degrades when a piece of data is missing instead of inventing one', () => {
    expect(formatRunLabel('Only a subject')).toBe('Only a subject');
    expect(formatRunLabel({ prompt: 'No status yet', created_at: '2026-12-09T10:00:00Z' }))
      .toBe('No status yet — 09 Dec');
    expect(formatRunLabel('', '', null)).toBe('Unnamed run');
  });

  it('collapses ragged whitespace coming from the API', () => {
    expect(formatRunLabel('  messy\n multi   space ', 'failed', '2026-12-09T10:00:00Z'))
      .toBe('messy multi space — failed 09 Dec');
  });
});

describe('sanitizeIdDisplay', () => {
  it('swaps slashes for dashes and squashes whitespace', () => {
    expect(sanitizeIdDisplay('Pipeline 12/9/2026')).toBe('Pipeline 12-9-2026');
    expect(sanitizeIdDisplay('  a   b\n c ')).toBe('a b c');
    expect(sanitizeIdDisplay(null)).toBe('');
    expect(sanitizeIdDisplay(undefined)).toBe('');
  });
});

describe('formatRunDateStamp', () => {
  it('stamps DD Mon in UTC', () => {
    expect(formatRunDateStamp('2026-12-09T23:30:00Z')).toBe('09 Dec');
  });

  it('returns an empty string for junk rather than "Invalid Date"', () => {
    expect(formatRunDateStamp('not-a-date')).toBe('');
    expect(formatRunDateStamp(null)).toBe('');
  });
});

describe('bucketFromRunStatus', () => {
  it('maps backend SessionState vocabulary onto UI buckets', () => {
    expect(bucketFromRunStatus('CODING')).toBe('running');
    expect(bucketFromRunStatus('HUMAN_REVIEW')).toBe('awaiting_human');
    expect(bucketFromRunStatus('ESCALATE')).toBe('awaiting_human');
    expect(bucketFromRunStatus('COMPLETED')).toBe('completed');
    expect(bucketFromRunStatus('failed')).toBe('failed');
    expect(bucketFromRunStatus('')).toBe('unknown');
    expect(bucketFromRunStatus('SOMETHING_NEW')).toBe('unknown');
  });
});

describe('list helpers', () => {
  const runs = [
    { id: 'r-1', name: 'Alpha stack', status: 'FAILED', created_at: '2026-12-01T10:00:00Z' },
    { id: 'r-2', name: 'Beta stack', status: 'COMPLETED', created_at: '2026-12-09T10:00:00Z' },
    { id: 'r-3', name: 'Gamma stack', status: 'HUMAN_REVIEW', created_at: '2026-12-05T10:00:00Z' },
  ];

  it('matches searches over name, id, status and date', () => {
    expect(matchesRunQuery(runs[1], 'beta')).toBe(true);
    expect(matchesRunQuery(runs[0], 'r-1')).toBe(true);
    expect(matchesRunQuery(runs[2], 'human_review')).toBe(true);
    expect(matchesRunQuery(runs[1], '09 dec')).toBe(true);
    expect(matchesRunQuery(runs[0], 'gamma')).toBe(false);
    expect(matchesRunQuery(runs[0], '   ')).toBe(true);
  });

  it('sorts newest / oldest / name / status', () => {
    expect(filterAndSortRuns(runs, { sort: 'newest' }).map((r) => r.id)).toEqual(['r-2', 'r-3', 'r-1']);
    expect(filterAndSortRuns(runs, { sort: 'oldest' }).map((r) => r.id)).toEqual(['r-1', 'r-3', 'r-2']);
    expect(filterAndSortRuns(runs, { sort: 'name' }).map((r) => r.id)).toEqual(['r-1', 'r-2', 'r-3']);
    expect(filterAndSortRuns(runs, { sort: 'status' }).map((r) => r.id)).toEqual(['r-1', 'r-3', 'r-2']);
  });

  it('combines the status bucket filter with the query', () => {
    expect(filterAndSortRuns(runs, { bucket: 'failed' }).map((r) => r.id)).toEqual(['r-1']);
    expect(filterAndSortRuns(runs, { bucket: 'awaiting_human', query: 'gamma' }).map((r) => r.id)).toEqual(['r-3']);
    expect(compareRuns(runs[0], runs[1], 'newest')).toBeGreaterThan(0);
  });
});

describe('runDetailPath', () => {
  it('points at the route App.tsx registers', () => {
    expect(runDetailPath('sess-42')).toBe('/pipelines/sess-42');
  });

  it('falls back to the list when there is no id, and escapes awkward ids', () => {
    expect(runDetailPath('')).toBe('/pipelines');
    expect(runDetailPath('a/b')).toBe('/pipelines/a-b');
    expect(runDetailPath('has space')).toBe('/pipelines/has%20space');
  });
});

describe('humanizeRunStatus', () => {
  it('maps known backend enums to sentence-form copy', () => {
    expect(humanizeRunStatus('HUMAN_REVIEW')).toBe('Awaiting review');
    expect(humanizeRunStatus('RUNNING')).toBe('Running');
    expect(humanizeRunStatus('IN_PROGRESS')).toBe('Running');
    expect(humanizeRunStatus('in progress')).toBe('Running');
    expect(humanizeRunStatus('COMPLETED')).toBe('Completed');
    expect(humanizeRunStatus('SUCCESS')).toBe('Completed');
    expect(humanizeRunStatus('FAILED')).toBe('Failed');
    expect(humanizeRunStatus('QUEUED')).toBe('Queued');
    expect(humanizeRunStatus('PENDING')).toBe('Queued');
  });

  it('falls back to title-cased words for unknown statuses', () => {
    expect(humanizeRunStatus('Weird_State')).toBe('Weird state');
  });

  it('returns an empty string for empty/null/undefined input', () => {
    expect(humanizeRunStatus('')).toBe('');
    expect(humanizeRunStatus(null)).toBe('');
    expect(humanizeRunStatus(undefined)).toBe('');
  });
});


describe('truncateAtWordBoundary', () => {
  it('leaves a short prompt unchanged', () => {
    expect(truncateAtWordBoundary('Attach an IAM policy to the lambda'))
      .toBe('Attach an IAM policy to the lambda');
  });

  it('cuts a 60-char multi-word prompt at the last space <= 48 and ends with an ellipsis', () => {
    const prompt = 'Attach an IAM policy to the lambda function that reads images from S3 and writes them back';
    expect(prompt.length).toBeGreaterThan(48);
    const out = truncateAtWordBoundary(prompt);
    expect(out.endsWith('…')).toBe(true);
    expect(out.length).toBeLessThanOrEqual(48);
    // The cut is word-boundary safe: no partial trailing word.
    expect(prompt.startsWith(out.slice(0, -1))).toBe(true);
    expect(/\s$/.test(out.slice(0, -1))).toBe(false);
  });

  it('hard-cuts an 80-char single word at exactly 48 chars plus an ellipsis', () => {
    const word = 'a'.repeat(80);
    expect(truncateAtWordBoundary(word)).toBe(`${'a'.repeat(48)}…`);
  });

  it('collapses whitespace before measuring', () => {
    expect(truncateAtWordBoundary('  Ship   an\nS3\t bucket  for   blog  images  '))
      .toBe('Ship an S3 bucket for blog images');
  });

  it('returns an empty string for null or empty input', () => {
    expect(truncateAtWordBoundary(null)).toBe('');
    expect(truncateAtWordBoundary(undefined)).toBe('');
    expect(truncateAtWordBoundary('')).toBe('');
  });
});
