// SPDX-License-Identifier: MPL-2.0
/**
 * P0.5 — project display helpers are PURE functions, so they get pure tests
 * (the tests/RunLabels.test.ts precedent).
 */
import { describe, expect, it } from 'vitest';
import { projectDisplayNames, sortByUpdatedDesc } from '../utils/projectDisplay';

const DUP_A = { id: 'aaaa1111-0000-0000-0000-000000000001', name: 'prod-aws-platform' };
const DUP_B = { id: 'bbbb2222-0000-0000-0000-000000000002', name: 'prod-aws-platform' };
const UNIQUE = { id: 'cccc3333-0000-0000-0000-000000000003', name: 'edtech-prod-platform' };

describe('projectDisplayNames', () => {
  it('suffixes only names occurring >= 2 times, as "name · <first4idchars>"', () => {
    const map = projectDisplayNames([DUP_A, DUP_B, UNIQUE]);
    expect(map.get(DUP_A.id)).toBe('prod-aws-platform · aaaa');
    expect(map.get(DUP_B.id)).toBe('prod-aws-platform · bbbb');
  });

  it('leaves unique names untouched', () => {
    const map = projectDisplayNames([DUP_A, DUP_B, UNIQUE]);
    expect(map.get(UNIQUE.id)).toBe('edtech-prod-platform');
  });

  it('makes duplicate display names mutually distinct', () => {
    const map = projectDisplayNames([DUP_A, DUP_B]);
    expect(map.get(DUP_A.id)).not.toBe(map.get(DUP_B.id));
  });

  it('handles empty and single-element lists', () => {
    expect(projectDisplayNames([])).toEqual(new Map());
    const solo = projectDisplayNames([UNIQUE]);
    expect(solo.get(UNIQUE.id)).toBe('edtech-prod-platform');
  });

  it('suffixes every member of a three-way duplicate group', () => {
    const third = { id: 'dddd4444-0000-0000-0000-000000000004', name: 'shared-name' };
    const map = projectDisplayNames([
      { id: 'eeee5555-0000-0000-0000-000000000005', name: 'shared-name' },
      third,
      { id: 'ffff6666-0000-0000-0000-000000000006', name: 'shared-name' },
    ]);
    expect(map.get(third.id)).toBe('shared-name · dddd');
    for (const value of map.values()) expect(value).toContain(' · ');
  });
});

describe('sortByUpdatedDesc', () => {
  it('orders by updated_at descending', () => {
    const sorted = sortByUpdatedDesc([
      { id: 'old', updated_at: '2026-01-01T00:00:00Z' },
      { id: 'new', updated_at: '2026-12-09T00:00:00Z' },
      { id: 'mid', updated_at: '2026-06-01T00:00:00Z' },
    ]);
    expect(sorted.map((p) => p.id)).toEqual(['new', 'mid', 'old']);
  });

  it('falls back to created_at when updated_at is missing', () => {
    const sorted = sortByUpdatedDesc([
      { id: 'a', created_at: '2026-01-01T00:00:00Z' },
      { id: 'b', created_at: '2026-12-09T00:00:00Z' },
    ]);
    expect(sorted.map((p) => p.id)).toEqual(['b', 'a']);
  });

  it('prefers updated_at over created_at', () => {
    const sorted = sortByUpdatedDesc([
      { id: 'a', created_at: '2026-12-09T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' },
      { id: 'b', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-06-01T00:00:00Z' },
    ]);
    expect(sorted.map((p) => p.id)).toEqual(['b', 'a']);
  });

  it('is stable on ties (keeps API order)', () => {
    const sorted = sortByUpdatedDesc([
      { id: 'first', updated_at: '2026-06-01T00:00:00Z' },
      { id: 'second', updated_at: '2026-06-01T00:00:00Z' },
      { id: 'third', updated_at: '2026-06-01T00:00:00Z' },
    ]);
    expect(sorted.map((p) => p.id)).toEqual(['first', 'second', 'third']);
  });

  it('tolerates null/undefined timestamps, sinking them to the end', () => {
    const sorted = sortByUpdatedDesc([
      { id: 'stamped', updated_at: '2026-01-01T00:00:00Z' },
      { id: 'nulls', updated_at: null, created_at: null },
      { id: 'missing', updated_at: undefined },
    ] as Array<{ id: string; updated_at?: string | null; created_at?: string | null }>);
    expect(sorted[0].id).toBe('stamped');
    expect(sorted.map((p) => p.id).slice(1)).toEqual(['nulls', 'missing']);
  });

  it('does not mutate the input list', () => {
    const input = [
      { id: 'old', updated_at: '2026-01-01T00:00:00Z' },
      { id: 'new', updated_at: '2026-12-09T00:00:00Z' },
    ];
    sortByUpdatedDesc(input);
    expect(input.map((p) => p.id)).toEqual(['old', 'new']);
  });
});
