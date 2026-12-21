// SPDX-License-Identifier: MPL-2.0
/**
 * T8 — pure diff helpers (pipeline/hunkApply).
 *
 * Pins the SAFETY rule of the stage-fix loop: a hunk whose context does not
 * match the current buffer lands in `conflicts` and is NEVER force-applied.
 */
import { describe, expect, it } from 'vitest';

import { applyHunks, hunkStartLine, parseHunkLines } from '../pipeline/hunkApply';

const HUNK = [
  '@@ -1,3 +1,4 @@',
  ' resource "aws_s3_bucket" "b" {',
  '-  acl = "public-read"',
  '+  acl = "private"',
  '+  versioning { enabled = true }',
  ' }',
].join('\n');

const BASE = ['resource "aws_s3_bucket" "b" {', '  acl = "public-read"', '}'].join('\n');

describe('parseHunkLines', () => {
  it('classifies header / add / del / context lines and strips markers', () => {
    const lines = parseHunkLines(HUNK);
    expect(lines[0]).toEqual({ kind: 'header', text: '@@ -1,3 +1,4 @@' });
    expect(lines[1]).toEqual({ kind: 'ctx', text: 'resource "aws_s3_bucket" "b" {' });
    expect(lines[2]).toEqual({ kind: 'del', text: '  acl = "public-read"' });
    expect(lines[3]).toEqual({ kind: 'add', text: '  acl = "private"' });
    expect(lines[4]).toEqual({ kind: 'add', text: '  versioning { enabled = true }' });
    expect(lines[5]).toEqual({ kind: 'ctx', text: '}' });
  });

  it('an empty hunk text parses to zero lines', () => {
    expect(parseHunkLines('')).toEqual([]);
    expect(parseHunkLines('\n')).toEqual([]);
  });
});

describe('hunkStartLine', () => {
  it('reads the new-file start line from the @@ header', () => {
    expect(hunkStartLine(HUNK)).toBe(1);
    expect(hunkStartLine('@@ -10,2 +42,7 @@ func thing() {')).toBe(42);
  });

  it('returns null when there is no @@ header', () => {
    expect(hunkStartLine('+just an addition')).toBeNull();
    expect(hunkStartLine('')).toBeNull();
  });
});

describe('applyHunks', () => {
  it('applies a single hunk by exact context match', () => {
    const result = applyHunks(BASE, [{ hunk_text: HUNK, accepted: true }]);
    expect(result.conflicts).toEqual([]);
    expect(result.content).toBe(
      ['resource "aws_s3_bucket" "b" {', '  acl = "private"', '  versioning { enabled = true }', '}'].join('\n')
    );
  });

  it('composes multiple hunks sequentially against the evolving buffer', () => {
    const base = ['a', 'b', 'c', 'd', 'e'].join('\n');
    const h1 = ['@@ -1,1 +1,2 @@', ' a', '+A'].join('\n');
    const h2 = ['@@ -4,1 +5,2 @@', ' d', '+D'].join('\n');
    const result = applyHunks(base, [
      { hunk_text: h1, accepted: true },
      { hunk_text: h2, accepted: true },
    ]);
    expect(result.conflicts).toEqual([]);
    expect(result.content.split('\n')).toEqual(['a', 'A', 'b', 'c', 'd', 'D', 'e']);
  });

  it('reports context misses as conflict indices and never force-applies', () => {
    const ghost = ['@@ -1,1 +1,2 @@', ' zzz missing context', '+injected'].join('\n');
    const result = applyHunks(BASE, [
      { hunk_text: HUNK, accepted: true },
      { hunk_text: ghost, accepted: true },
    ]);
    expect(result.conflicts).toEqual([1]);
    // The FIRST hunk still applied; the conflicting one left NOTHING behind.
    expect(result.content).not.toContain('injected');
    expect(result.content).toContain('acl = "private"');
  });

  it('skips unaccepted hunks entirely', () => {
    const result = applyHunks(BASE, [{ hunk_text: HUNK, accepted: false }]);
    expect(result.content).toBe(BASE);
    expect(result.conflicts).toEqual([]);
  });

  it('leaves the content unchanged for an empty hunk list', () => {
    const result = applyHunks(BASE, []);
    expect(result.content).toBe(BASE);
    expect(result.conflicts).toEqual([]);
  });

  it('deletes lines when a hunk only removes them', () => {
    const delOnly = ['@@ -2,1 +1,0 @@', '-  acl = "public-read"'].join('\n');
    const result = applyHunks(BASE, [{ hunk_text: delOnly, accepted: true }]);
    expect(result.conflicts).toEqual([]);
    expect(result.content.split('\n')).toEqual(['resource "aws_s3_bucket" "b" {', '}']);
  });
});
