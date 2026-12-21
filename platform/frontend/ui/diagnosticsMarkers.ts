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
  /**
   * P2b: true marks a FILE-LEVEL problem (e.g. a security finding without a
   * line): it is listed in the Problems pane but never squiggled in the editor.
   * Only the security mapper sets this; existing producers leave it undefined
   * (undefined ≡ false), so validate-path behaviour is untouched.
   */
  fileScope?: boolean;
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

// ---------------------------------------------------------------------------
// P2b — Security findings mapping (ADDITIVE only; nothing above changes)
// ---------------------------------------------------------------------------

/**
 * Shape of one finding as delivered by `POST /api/tofu/<sid>/security`
 * (backend `Finding.to_dict`). Consumption stays lenient: guard every field
 * before trusting it.
 */
export interface SecurityFinding {
  scanner: string;
  check_id: string;
  severity: string;
  file?: string | null;
  line?: number | null;
  message: string;
}

/**
 * Case-insensitive security severity vocabulary (→ UI severity). CRITICAL/HIGH
 * are errors, MEDIUM a warning, LOW informational; anything else (including
 * UNKNOWN/empty) degrades to the module's established middle ground.
 */
export function toSecuritySeverity(raw: string | undefined | null): ProblemSeverity {
  const normalized = typeof raw === 'string' ? raw.trim().toLowerCase() : '';
  switch (normalized) {
    case 'critical':
    case 'high':
      return 'error';
    case 'medium':
      return 'warning';
    case 'low':
      return 'info';
    default:
      return 'warning';
  }
}

/**
 * Source chip shown next to a security problem: `checkov · CKV_AWS_20`
 * (U+00B7 middle dot, spaces included). Missing parts fall back to the other;
 * both missing → plain 'security'.
 */
export function securitySourceChip(finding: SecurityFinding): string {
  const scanner = typeof finding?.scanner === 'string' ? finding.scanner.trim() : '';
  const checkId = typeof finding?.check_id === 'string' ? finding.check_id.trim() : '';
  if (scanner && checkId) return `${scanner} · ${checkId}`;
  if (scanner) return scanner;
  if (checkId) return checkId;
  return 'security';
}

/**
 * Convert security findings into NormalizedProblems. Findings without a file
 * are still returned (the Problems pane lists file-less problems fine); the
 * caller decides marker eligibility via {@link markerEligibleProblems}.
 * `line` PRESERVES null — it is NOT collapsed to 1 (that collapse belongs to
 * the marker layer only).
 */
export function securityFindingsToProblems(findings: SecurityFinding[]): NormalizedProblem[] {
  if (!Array.isArray(findings)) return [];
  const problems: NormalizedProblem[] = [];
  findings.forEach((finding, index) => {
    if (!finding || typeof finding !== 'object') return;
    const file =
      typeof finding.file === 'string' && finding.file.trim() ? finding.file.trim() : null;
    const line =
      typeof finding.line === 'number' && Number.isFinite(finding.line) ? finding.line : null;
    problems.push({
      id: `sec-${index}`,
      severity: toSecuritySeverity(finding.severity),
      message: typeof finding.message === 'string' ? finding.message : '',
      file,
      line,
      column: null,
      source: securitySourceChip(finding),
      fileScope: line == null,
    });
  });
  return problems;
}

/**
 * The single "no squiggle for file-scope problems" contract: strip problems
 * flagged `fileScope === true` before handing the list to
 * {@link diagnosticsToFileMarkers}. Non-array input yields an empty list.
 */
export function markerEligibleProblems(list: NormalizedProblem[]): NormalizedProblem[] {
  if (!Array.isArray(list)) return [];
  return list.filter((problem) => problem && problem.fileScope !== true);
}

/**
 * T6 (additive): pure staleness guard for ASYNC marker batches. Returns true
 * when a batch was computed against a superseded model version — the caller
 * must drop it instead of squiggling positions that no longer exist. A
 * `undefined`/`null` origin marks the synchronous path (the batch was built
 * from data already in hand), which is never stale.
 */
export function shouldDropStaleMarkers(
  currentVersionId: number,
  originVersionId: number | undefined | null
): boolean {
  return typeof originVersionId === 'number' && originVersionId !== currentVersionId;
}

// ---------------------------------------------------------------------------
// F5 (t_5642a0b1) — CM lint-advisory ingestion (ADDITIVE only; nothing above
// changes). The CM track runs ansible-lint / cookstyle / puppet-lint; until a
// backend event carries their results, hosts may feed advisories through
// MonacoWorkspacePanel's optional `cmAdvisories` prop. Advisories are
// NON-BLOCKING by definition: severity is always 'info' and the derived
// source '<tool>-lint' classifies into the pane's Lint group, which never
// renders fix affordances (fenced by the P4 suite in ProblemsPane.test.tsx).
// `fileScope: true` keeps advisories out of the editor squiggles — this card
// wires the Problems pane only.
//
// FEEDING CONTRACT (no backend event exists yet — do not invent one): the
// natural source is services/cm_stages.py SessionEventBridge, which already
// publishes STAGE_STARTED / STAGE_FINISHED / LOG_ENTRY frames on the pipeline
// session channel with stage=configure|verify. A future additive frame (e.g.
// CM_ADVISORIES, or an `advisories` array on STAGE_FINISHED) carrying lint
// records parsed from cm_runner's ansible-lint / cookstyle / puppet-lint
// output — each {tool, message, file, line, column?, snippet?} — would be
// surfaced by hooks/usePipelineWebSocket.ts (or a small dedicated hook) and
// handed to MonacoWorkspacePanel's cmAdvisories prop.
// ---------------------------------------------------------------------------

/**
 * One CM lint advisory as delivered by a host. Lenient on every field: the
 * pane must never crash on a malformed advisory (mirrors SecurityFinding).
 */
export interface CmLintAdvisory {
  /** Bare linter family name, e.g. 'ansible', 'chef', 'puppet'. A trailing
   *  '-lint' is tolerated and never doubled. Empty/missing falls back to 'cm'. */
  tool?: string | null;
  message?: string | null;
  file?: string | null;
  line?: number | null;
  column?: number | null;
  snippet?: string | null;
}

/** Source chip for a CM lint advisory: '<tool>-lint' (suffix never doubled). */
export function cmLintSource(tool: string | null | undefined): string {
  const normalized = typeof tool === 'string' ? tool.trim().toLowerCase() : '';
  if (!normalized) return 'cm-lint';
  return /-lint$/.test(normalized) ? normalized : `${normalized}-lint`;
}

/**
 * Convert CM lint advisories into NormalizedProblems. Severity is ALWAYS
 * 'info' (advisories never block, whatever a payload claims) and fileScope is
 * ALWAYS true (listed in the pane, never squiggled). Entries without a usable
 * message are dropped. Non-array input yields an empty list.
 */
export function cmAdvisoriesToProblems(
  advisories: CmLintAdvisory[] | null | undefined
): NormalizedProblem[] {
  if (!Array.isArray(advisories)) return [];
  const problems: NormalizedProblem[] = [];
  advisories.forEach((advisory, index) => {
    if (!advisory || typeof advisory !== 'object') return;
    const message = typeof advisory.message === 'string' ? advisory.message.trim() : '';
    if (!message) return;
    const file =
      typeof advisory.file === 'string' && advisory.file.trim() ? advisory.file.trim() : null;
    const line =
      typeof advisory.line === 'number' && Number.isFinite(advisory.line) ? advisory.line : null;
    const column =
      typeof advisory.column === 'number' && Number.isFinite(advisory.column)
        ? advisory.column
        : null;
    const snippet =
      typeof advisory.snippet === 'string' && advisory.snippet.trim() ? advisory.snippet : null;
    problems.push({
      id: `cm-lint-${index}`,
      severity: 'info',
      message,
      file,
      line,
      column,
      snippet,
      source: cmLintSource(advisory.tool),
      fileScope: true,
    });
  });
  return problems;
}

export default diagnosticsToFileMarkers;
