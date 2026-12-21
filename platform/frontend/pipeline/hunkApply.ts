// SPDX-License-Identifier: MPL-2.0
/**
 * hunkApply — pure unified-diff helpers for the T8 stage-fix loop.
 *
 * Diff-DOMAIN logic (not transport): the proposal card renders these rows and
 * the workspace panel applies accepted hunks to editor buffers. Everything
 * here is PURE — no fetch, no DOM, no monaco — so it stays exhaustively
 * unit-testable (tests/hunkApply.test.ts).
 *
 * SAFETY RULE: a hunk whose context does not match the current buffer is
 * reported in `conflicts` and NEVER force-applied. Partial silent application
 * is forbidden: the caller decides what to do with the conflict list (T8's
 * panel aborts the whole accept round on any conflict).
 */

export type HunkLineKind = 'add' | 'del' | 'ctx' | 'header';

export interface HunkLine {
  kind: HunkLineKind;
  /** Line content WITHOUT the leading +/-/space marker ('header' keeps '@@…'). */
  text: string;
}

/** Split a raw hunk_text into typed display lines. */
export function parseHunkLines(hunkText: string): HunkLine[] {
  const normalized = hunkText.endsWith('\n') ? hunkText.slice(0, -1) : hunkText;
  if (normalized === '') return [];
  return normalized.split('\n').map((raw): HunkLine => {
    if (raw.startsWith('@@')) return { kind: 'header', text: raw };
    if (raw.startsWith('+')) return { kind: 'add', text: raw.slice(1) };
    if (raw.startsWith('-')) return { kind: 'del', text: raw.slice(1) };
    // Context lines carry a single leading space; bare '' counts as empty ctx.
    return { kind: 'ctx', text: raw.startsWith(' ') ? raw.slice(1) : raw };
  });
}

/** New-file start line from the `@@ -a,b +c,d @@` header (1-based); null if absent. */
export function hunkStartLine(hunkText: string): number | null {
  const match = /@@\s*-\d+(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s*@@/.exec(hunkText);
  if (!match || !match[1]) return null;
  const parsed = Number.parseInt(match[1], 10);
  return Number.isFinite(parsed) ? parsed : null;
}

export interface ApplyHunkInput {
  hunk_text: string;
  /** Unaccepted hunks are skipped entirely (never touch the base). */
  accepted: boolean;
}

export interface ApplyHunksResult {
  content: string;
  /** Indices (into the INPUT array) of accepted hunks that did not apply. */
  conflicts: number[];
}

/** Exact block of base lines a hunk must find before it may be applied. */
const anchorSequence = (lines: HunkLine[]): string[] =>
  lines.filter((line) => line.kind === 'ctx' || line.kind === 'del').map((line) => line.text);

/** Replacement the hunk writes in place of its anchor sequence. */
const replacementSequence = (lines: HunkLine[]): string[] =>
  lines.filter((line) => line.kind !== 'del' && line.kind !== 'header').map((line) => line.text);

/**
 * Sequential context-match application of unified-diff hunks.
 *
 * Each accepted hunk's ctx+del lines are searched, in order, against the
 * CURRENT lines (so multi-hunk compositions see earlier hunks' results). A
 * hunk whose anchor block is not found lands in `conflicts` untouched — hunks
 * are never force-applied. Empty input → base returned unchanged.
 */
export function applyHunks(baseContent: string, hunks: ApplyHunkInput[]): ApplyHunksResult {
  const conflicts: number[] = [];
  let lines = baseContent.split('\n');

  hunks.forEach((hunk, index) => {
    if (!hunk.accepted) return;
    const parsed = parseHunkLines(hunk.hunk_text);
    const anchor = anchorSequence(parsed);
    const replacement = replacementSequence(parsed);
    if (parsed.length === 0) return; // nothing to do — not a conflict

    const found = findAnchor(lines, anchor);
    if (found < 0) {
      conflicts.push(index);
      return;
    }
    lines = [...lines.slice(0, found), ...replacement, ...lines.slice(found + anchor.length)];
  });

  return { content: lines.join('\n'), conflicts };
}

/** First index where `anchor` matches consecutive lines exactly; -1 if none. */
function findAnchor(lines: string[], anchor: string[]): number {
  if (anchor.length === 0) return -1;
  for (let start = 0; start + anchor.length <= lines.length; start += 1) {
    let matched = true;
    for (let offset = 0; offset < anchor.length; offset += 1) {
      if (lines[start + offset] !== anchor[offset]) {
        matched = false;
        break;
      }
    }
    if (matched) return start;
  }
  return -1;
}
