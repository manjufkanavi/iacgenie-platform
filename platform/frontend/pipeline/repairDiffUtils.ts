// SPDX-License-Identifier: MPL-2.0
/**
 * Pure diff helpers for the AI-repair review modal (VFY-1.4).
 *
 * Everything here is arithmetic over strings the SERVER gave us: the retained
 * pre-run snapshot bodies versus the bodies the sandbox holds right now. No
 * heuristics, no placeholders — a file only appears in the result when its
 * content genuinely differs.
 */
import type { DiffResource } from './DiffPanel';

export interface RepairFileDiff {
  path: string;
  before: string;
  after: string;
  added: number;
  removed: number;
}

/**
 * Split into logical lines. An empty body contributes ZERO lines (so creating a
 * file is pure addition) and one terminating newline is not a phantom line.
 */
const splitLines = (value: string): string[] => {
  if (value === '') return [];
  return value.endsWith('\n') ? value.slice(0, -1).split('\n') : value.split('\n');
};

const coerce = (value: unknown): string => (typeof value === 'string' ? value : '');

/** Last path segment (Linux and Windows separators both tolerated). */
const baseName = (filePath: string): string => {
  const slash = Math.max(filePath.lastIndexOf('/'), filePath.lastIndexOf('\\'));
  return slash >= 0 ? filePath.slice(slash + 1) : filePath;
};

/**
 * Line-level churn between two versions of one file.
 *
 * The common leading run and the common trailing run of identical lines are
 * trimmed away first; what remains on each side is counted. Identical inputs are
 * short-circuited to {0, 0} so a byte-equal comparison never reports noise.
 */
export function lineStats(before: string, after: string): { added: number; removed: number } {
  const beforeText = coerce(before);
  const afterText = coerce(after);
  if (beforeText === afterText) return { added: 0, removed: 0 };

  const beforeLines = splitLines(beforeText);
  const afterLines = splitLines(afterText);
  const shortest = Math.min(beforeLines.length, afterLines.length);

  let prefix = 0;
  while (prefix < shortest && beforeLines[prefix] === afterLines[prefix]) {
    prefix += 1;
  }

  let suffix = 0;
  while (
    suffix < shortest - prefix &&
    beforeLines[beforeLines.length - 1 - suffix] === afterLines[afterLines.length - 1 - suffix]
  ) {
    suffix += 1;
  }

  return {
    added: afterLines.length - prefix - suffix,
    removed: beforeLines.length - prefix - suffix,
  };
}

interface RawFileSet {
  path: string;
  content: string;
}

const toIndex = (files: RawFileSet[] | null | undefined): Map<string, string> => {
  const indexed = new Map<string, string>();
  if (!Array.isArray(files)) return indexed;
  for (const entry of files) {
    if (!entry || typeof entry.path !== 'string' || !entry.path) continue;
    indexed.set(entry.path, coerce(entry.content)); // duplicates: last writer wins
  }
  return indexed;
};

/**
 * Union of both path sets, restricted to files whose content actually differs.
 * Created files arrive with `before === ''`, deleted files with `after === ''`.
 * Sorted by path so the modal is deterministic across probes.
 */
export function computeFileDiffs(
  beforeFiles: Array<{ path: string; content: string }>,
  afterFiles: Array<{ path: string; content: string }>
): RepairFileDiff[] {
  const beforeIndex = toIndex(beforeFiles);
  const afterIndex = toIndex(afterFiles);

  const paths = new Set<string>(beforeIndex.keys());
  afterIndex.forEach((_content, path) => paths.add(path));

  const diffs: RepairFileDiff[] = [];
  Array.from(paths)
    .sort()
    .forEach((path) => {
      const before = beforeIndex.get(path) ?? '';
      const after = afterIndex.get(path) ?? '';
      if (before === after) return;
      const stats = lineStats(before, after);
      diffs.push({ path, before, after, added: stats.added, removed: stats.removed });
    });

  return diffs;
}

/**
 * Adapt file diffs onto the existing {@link DiffResource} shape so the (already
 * shipped, previously unused) DiffPanel can summarise them without new UI.
 */
export function mapToDiffResources(diffs: RepairFileDiff[]): DiffResource[] {
  if (!Array.isArray(diffs)) return [];
  return diffs.map((diff) => ({
    address: diff.path,
    type: 'file',
    name: baseName(diff.path),
    action: diff.before === '' ? 'create' : 'update',
    provider: 'opentofu',
    changes: {
      removed: { old: diff.removed },
      added: { new: diff.added },
    },
  }));
}

export default computeFileDiffs;
