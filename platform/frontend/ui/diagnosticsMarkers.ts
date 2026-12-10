// SPDX-License-Identifier: MPL-2.0
/**
 * Diagnostics normalisation — the bridge between the OpenTofu/backend problem
 * payloads and Monaco squiggly markers (VFY-1.4).
 *
 * Deliberately PURE and free of side effects: `monaco-editor` is imported for
 * TYPES ONLY so unit tests exercise this module without ever booting the editor
 * bundle. Severity numbers below mirror `monaco.MarkerSeverity`
 * (Hint = 1, Info = 2, Warning = 4, Error = 8) and are kept as literals for the
 * very same reason.
 *
 * Honesty rules:
 *  - A marker message is the diagnostic message and NOTHING ELSE. Snippets stay
 *    in the Problems pane where the surrounding source can be shown verbatim.
 *  - Problems without a file cannot become markers (there is no model to hang
 *    them on); the caller decides what to do with them.
 */
import type { editor as MonacoEditorNamespace } from 'monaco-editor';

/** Monaco's marker shape, aliased so this module stays a plain-data contract. */
export type IMarkerData = MonacoEditorNamespace.IMarkerData;

/** Owner string handed to `monaco.editor.setModelMarkers` so we never fight
 *  other providers for ownership of the same model. */
export const MARKER_OWNER = 'iacgenie-diagnostics';

export type ProblemSeverity = 'error' | 'warning' | 'info';

export interface NormalizedProblem {
  id: string;
  severity: ProblemSeverity;
  message: string;
  file?: string | null;
  line?: number | null;
  column?: number | null;
  snippet?: string | null;
  /** Where the problem came from, e.g. 'opentofu' or 'validator'. */
  source?: string;
}

/** Lenient severity coercion — servers disagree on vocabulary, editors do not. */
export function toProblemSeverity(raw: string | undefined | null): ProblemSeverity {
  const normalized = typeof raw === 'string' ? raw.trim().toLowerCase() : '';
  switch (normalized) {
    case 'error':
      return 'error';
    case 'warning':
    case 'warn':
      return 'warning';
    case 'info':
    case 'notice':
    case 'hint':
      return 'info';
    default:
      // Unknown severities degrade to the middle ground: visible, not alarming.
      return 'warning';
  }
}

/** Values of `monaco.MarkerSeverity` (kept literal: no runtime monaco import). */
export function monacoSeverity(sev: ProblemSeverity): number {
  switch (sev) {
    case 'error':
      return 8;
    case 'warning':
      return 4;
    default:
      return 2;
  }
}

/** Last path segment. Both separators tolerated: sandboxes are Linux, users are not. */
const baseName = (filePath: string): string => {
  const slash = Math.max(filePath.lastIndexOf('/'), filePath.lastIndexOf('\\'));
  return slash >= 0 ? filePath.slice(slash + 1) : filePath;
};

/** Monaco positions are 1-based integers; anything unusable collapses to 1. */
const positiveLineOrColumn = (value: number | null | undefined): number => {
  if (typeof value !== 'number' || !Number.isFinite(value)) return 1;
  const floored = Math.floor(value);
  return floored < 1 ? 1 : floored;
};

/**
 * Group normalized problems into per-file marker lists.
 *
 * Keys are the problem `file` strings EXACTLY as supplied — resolving a key
 * against the open editor buffer is the caller's job (see {@link pickMarkerKey}).
 */
export function diagnosticsToFileMarkers(problems: NormalizedProblem[]): Map<string, IMarkerData[]> {
  const grouped = new Map<string, IMarkerData[]>();
  if (!Array.isArray(problems)) return grouped;

  const seen = new Set<string>();
  for (const problem of problems) {
    if (!problem || typeof problem.file !== 'string') continue;
    const file = problem.file.trim();
    if (!file) continue;

    const line = positiveLineOrColumn(problem.line);
    const column = positiveLineOrColumn(problem.column);
    const message = typeof problem.message === 'string' ? problem.message : '';

    const dedupeKey = `${file}\u0000${line}\u0000${column}\u0000${message}`;
    if (seen.has(dedupeKey)) continue;
    seen.add(dedupeKey);

    const marker: IMarkerData = {
      severity: monacoSeverity(toProblemSeverity(problem.severity)),
      startLineNumber: line,
      startColumn: column,
      endLineNumber: line,
      endColumn: column + 1,
      message,
    };

    const bucket = grouped.get(file);
    if (bucket) bucket.push(marker);
    else grouped.set(file, [marker]);
  }

  grouped.forEach((markers) => {
    markers.sort((left, right) => {
      if (left.startLineNumber !== right.startLineNumber) return left.startLineNumber - right.startLineNumber;
      return left.startColumn - right.startColumn;
    });
  });

  return grouped;
}

/**
 * Resolve a marker-group key for the file currently open in the editor.
 *
 * Exact match first; otherwise a UNIQUE basename match (so `modules/net/main.tf`
 * still decorates an opened `main.tf`). Ambiguity resolves to `null` rather than
 * guessing and painting the wrong buffer.
 */
export function pickMarkerKey(
  byFile: Map<string, IMarkerData[]>,
  fileName: string | null | undefined
): string | null {
  if (!(byFile instanceof Map)) return null;
  if (typeof fileName !== 'string') return null;
  const name = fileName.trim();
  if (!name) return null;
  if (byFile.has(name)) return name;

  const wanted = baseName(name);
  const candidates: string[] = [];
  byFile.forEach((_markers, key) => {
    if (baseName(key) === wanted) candidates.push(key);
  });
  return candidates.length === 1 ? candidates[0] : null;
}

export default diagnosticsToFileMarkers;
