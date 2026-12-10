// SPDX-License-Identifier: MPL-2.0
import { describe, expect, it } from 'vitest';
import {
  MARKER_OWNER,
  diagnosticsToFileMarkers,
  monacoSeverity,
  pickMarkerKey,
  toProblemSeverity,
} from '../ui/diagnosticsMarkers';
import type { NormalizedProblem } from '../ui/diagnosticsMarkers';

const problem = (overrides: Partial<NormalizedProblem>): NormalizedProblem => ({
  id: 'prob-0',
  severity: 'error',
  message: 'Unexpected token',
  ...overrides,
});

describe('diagnosticsMarkers', () => {
  it('maps the server severity vocabulary onto the three UI levels', () => {
    expect(MARKER_OWNER).toBe('iacgenie-diagnostics');
    expect(toProblemSeverity('error')).toBe('error');
    expect(toProblemSeverity('warning')).toBe('warning');
    expect(toProblemSeverity('warn')).toBe('warning');
    expect(toProblemSeverity('info')).toBe('info');
    expect(toProblemSeverity('notice')).toBe('info');
    expect(toProblemSeverity('hint')).toBe('info');
    expect(toProblemSeverity('fatal')).toBe('warning'); // unknown degrades, never guessed high
    expect(toProblemSeverity(undefined)).toBe('warning');
    expect(toProblemSeverity(null)).toBe('warning');
    expect(toProblemSeverity('')).toBe('warning');
  });

  it('exposes the numeric monaco.MarkerSeverity values', () => {
    expect(monacoSeverity('error')).toBe(8);
    expect(monacoSeverity('warning')).toBe(4);
    expect(monacoSeverity('info')).toBe(2);
  });

  it('groups markers per file and sorts them by line then column', () => {
    const grouped = diagnosticsToFileMarkers([
      problem({ id: 'a', message: 'third', file: 'main.tf', line: 9, column: 3 }),
      problem({ id: 'b', message: 'first', file: 'main.tf', line: 2, column: 7 }),
      problem({ id: 'c', message: 'other file', file: 'vars.tf', line: 1, column: 1 }),
      problem({ id: 'd', message: 'second', file: 'main.tf', line: 2, column: 1 }),
    ]);

    expect(Array.from(grouped.keys()).sort()).toEqual(['main.tf', 'vars.tf']);
    const main = grouped.get('main.tf') || [];
    expect(main.map((marker) => marker.message)).toEqual(['second', 'first', 'third']);
    expect(main[0]).toMatchObject({
      severity: 8,
      startLineNumber: 2,
      startColumn: 1,
      endLineNumber: 2,
      endColumn: 2,
    });
  });

  it('clamps unusable positions to the first cell of the document', () => {
    const grouped = diagnosticsToFileMarkers([
      problem({ id: 'z1', message: 'below the first line', file: 'main.tf', line: 0, column: 0 }),
      problem({ id: 'z2', message: 'negative coordinates', file: 'main.tf', line: -4, column: -2 }),
      problem({ id: 'z3', message: 'fractional coordinates', file: 'main.tf', line: 3.9, column: 7.2 }),
      problem({ id: 'z4', message: 'missing coordinates', file: 'main.tf', line: Number.NaN, column: undefined }),
    ]);
    const markers = grouped.get('main.tf') || [];
    expect(markers).toHaveLength(4);
    // Three unusable positions collapse onto 1:1 and sort ahead of the real one.
    expect(markers[0]).toMatchObject({ startLineNumber: 1, startColumn: 1 });
    expect(markers[1]).toMatchObject({ startLineNumber: 1, startColumn: 1 });
    expect(markers[2]).toMatchObject({ startLineNumber: 1, startColumn: 1 });
    expect(markers[3]).toMatchObject({ startLineNumber: 3, startColumn: 7 });
  });

  it('dedupes identical file/line/column/message triples', () => {
    const grouped = diagnosticsToFileMarkers([
      problem({ id: 'dup-1', file: 'main.tf', line: 4, column: 2, message: 'same' }),
      problem({ id: 'dup-2', file: 'main.tf', line: 4, column: 2, message: 'same' }),
      problem({ id: 'dup-3', file: 'main.tf', line: 4, column: 3, message: 'same' }),
      problem({ id: 'dup-4', file: 'main.tf', line: 4, column: 2, message: 'different' }),
    ]);
    const markers = grouped.get('main.tf') || [];
    expect(markers).toHaveLength(3);
    // Sorted by line then column: the two line-4 markers precede the line-4/col-3 twin.
    expect(markers.map((marker) => marker.startColumn)).toEqual([2, 2, 3]);
    expect(markers.map((marker) => marker.message)).toEqual(['same', 'different', 'same']);
  });

  it('never leaks snippets into the marker message', () => {
    const grouped = diagnosticsToFileMarkers([
      problem({
        id: 'snip',
        file: 'main.tf',
        line: 5,
        column: 1,
        message: 'Reference to undeclared input variable',
        snippet: '  value = var.nope',
      }),
    ]);
    const markers = grouped.get('main.tf') || [];
    expect(markers).toHaveLength(1);
    expect(markers[0].message).toBe('Reference to undeclared input variable');
    expect(JSON.stringify(markers)).not.toContain('var.nope');
  });

  it('skips problems without a usable file and returns an empty map for empty input', () => {
    expect(diagnosticsToFileMarkers([])).toEqual(new Map());
    const grouped = diagnosticsToFileMarkers([
      problem({ id: 'nofile', file: null }),
      problem({ id: 'blank', file: '   ' }),
      problem({ id: 'missing' }),
    ]);
    expect(grouped.size).toBe(0);
  });

  describe('pickMarkerKey', () => {
    const byFile = diagnosticsToFileMarkers([
      problem({ id: 'k1', file: 'modules/net/main.tf', line: 1, column: 1 }),
      problem({ id: 'k2', file: 'outputs.tf', line: 1, column: 1 }),
    ]);

    it('prefers an exact match', () => {
      expect(pickMarkerKey(byFile, 'modules/net/main.tf')).toBe('modules/net/main.tf');
    });

    it('falls back to a unique basename match', () => {
      const flat = diagnosticsToFileMarkers([
        problem({ id: 'f1', file: 'nested/deep/main.tf', line: 1, column: 1 }),
      ]);
      expect(pickMarkerKey(flat, 'main.tf')).toBe('nested/deep/main.tf');
    });

    it('returns null when basenames are ambiguous', () => {
      const ambiguous = diagnosticsToFileMarkers([
        problem({ id: 'amb-1', file: 'a/main.tf', line: 1, column: 1 }),
        problem({ id: 'amb-2', file: 'b/main.tf', line: 1, column: 1 }),
      ]);
      expect(pickMarkerKey(ambiguous, 'main.tf')).toBeNull();
    });

    it('returns null when nothing matches or no file is open', () => {
      expect(pickMarkerKey(byFile, 'nowhere.tf')).toBeNull();
      expect(pickMarkerKey(byFile, null)).toBeNull();
      expect(pickMarkerKey(byFile, undefined)).toBeNull();
      expect(pickMarkerKey(new Map(), 'main.tf')).toBeNull();
    });
  });
});
