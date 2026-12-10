// SPDX-License-Identifier: MPL-2.0
import { describe, expect, it } from 'vitest';
import { computeFileDiffs, lineStats, mapToDiffResources } from '../pipeline/repairDiffUtils';

describe('repairDiffUtils', () => {
  describe('lineStats', () => {
    it('reports nothing for identical bodies', () => {
      const body = 'resource "null_resource" "one" {}\n';
      expect(lineStats(body, body)).toEqual({ added: 0, removed: 0 });
      expect(lineStats('', '')).toEqual({ added: 0, removed: 0 });
    });

    it('counts only the changed middle of a shared prefix/suffix', () => {
      const before = 'a\nb\nc\nd\ne\n';
      const after = 'a\nb\nC changed\nD changed\ne\n';
      expect(lineStats(before, after)).toEqual({ added: 2, removed: 2 });
    });

    it('counts pure insertions and pure deletions', () => {
      expect(lineStats('a\nb\n', 'a\nb\nc\n')).toEqual({ added: 1, removed: 0 });
      expect(lineStats('a\nb\nc\n', 'a\nb\n')).toEqual({ added: 0, removed: 1 });
    });

    it('treats an empty body as zero lines', () => {
      expect(lineStats('', 'brand new file\n')).toEqual({ added: 1, removed: 0 });
      expect(lineStats('gone\n', '')).toEqual({ added: 0, removed: 1 });
    });
  });

  describe('computeFileDiffs', () => {
    it('returns changed, created and deleted files sorted by path', () => {
      const before = [
        { path: 'main.tf', content: 'resource "a" {} \n' },
        { path: 'obsolete.tf', content: 'resource "gone" {}\n' },
        { path: 'same.tf', content: 'untouched\n' },
      ];
      const after = [
        { path: 'main.tf', content: 'resource "a" { count = 2 }\n' },
        { path: 'same.tf', content: 'untouched\n' },
        { path: 'extra.tf', content: 'resource "new" {}\n' },
      ];

      const diffs = computeFileDiffs(before, after);
      expect(diffs.map((diff) => diff.path)).toEqual(['extra.tf', 'main.tf', 'obsolete.tf']);

      const main = diffs.find((diff) => diff.path === 'main.tf');
      expect(main?.before).toBe('resource "a" {} \n');
      expect(main?.after).toBe('resource "a" { count = 2 }\n');
      expect(main?.added).toBeGreaterThan(0);
      expect(main?.removed).toBeGreaterThan(0);

      const extra = diffs.find((diff) => diff.path === 'extra.tf');
      expect(extra?.before).toBe('');
      expect(extra?.removed).toBe(0);

      const obsolete = diffs.find((diff) => diff.path === 'obsolete.tf');
      expect(obsolete?.after).toBe('');
      expect(obsolete?.added).toBe(0);
    });

    it('returns an empty list when nothing changed', () => {
      const files = [{ path: 'main.tf', content: 'same\n' }];
      expect(computeFileDiffs(files, files)).toEqual([]);
      expect(computeFileDiffs([], [])).toEqual([]);
    });
  });

  describe('mapToDiffResources', () => {
    it('labels creations and updates and carries the line counts', () => {
      const resources = mapToDiffResources([
        { path: 'modules/net/main.tf', before: '', after: 'x\ny\n', added: 2, removed: 0 },
        { path: 'main.tf', before: 'old\n', after: 'new\n', added: 1, removed: 1 },
      ]);

      expect(resources).toHaveLength(2);
      expect(resources[0]).toMatchObject({
        address: 'modules/net/main.tf',
        type: 'file',
        name: 'main.tf',
        action: 'create',
        provider: 'opentofu',
      });
      expect(resources[0].changes).toEqual({ removed: { old: 0 }, added: { new: 2 } });
      expect(resources[1].action).toBe('update');
      expect(resources[1].changes).toEqual({ removed: { old: 1 }, added: { new: 1 } });
    });

    it('tolerates a non-array input', () => {
      expect(mapToDiffResources(null as unknown as never[])).toEqual([]);
    });
  });
});
