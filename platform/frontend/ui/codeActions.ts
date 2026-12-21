// SPDX-License-Identifier: MPL-2.0
/**
 * Quick-fix code actions (T6) — the lightbulb contract for HCL/Ruby/Puppet/YAML.
 *
 * Layering mirrors diagnosticsMarkers.ts: a PURE builder ({@link
 * buildQuickFixActions}) unit-testable without the Monaco runtime, plus a thin
 * idempotent registration wrapper. NO service imports live here — fixes arrive
 * through injected callbacks ({@link setCodeActionHandlers}), so this module
 * never invents APIs and never auto-applies anything.
 *
 * Honesty rules:
 *  - `isPreferred` is reserved for DETERMINISTIC fixes only (e.g. re-running
 *    the fmt stage); the AI action is a router into the existing remediation
 *    flow — never preferred, never auto-applied.
 *  - Every marker gets a "Fix with AI" action at EVERY severity, carrying the
 *    raw tool message verbatim (truncated for the title only).
 */
import * as monaco from 'monaco-editor';
import type { IMarkerData } from './diagnosticsMarkers';

/** A deterministic (non-AI) repair the host can run for a marker batch. */
export interface DeterministicFix {
  title: string;
  run: (markers: IMarkerData[]) => void | Promise<void>;
}

/** Host-provided callbacks. Injected via {@link setCodeActionHandlers}. */
export interface CodeActionHandlers {
  getDeterministicFixes: (languageId: string, markers: IMarkerData[]) => DeterministicFix[];
  onFixWithAI: (message: string, marker: IMarkerData) => void;
  onShowStageLog: () => void;
  onJumpToNextError: () => void;
}

/** Plain-data action shape — deliberately independent of monaco.languages.CodeAction. */
export interface QuickFixAction {
  title: string;
  /** Reserved for deterministic fixes ONLY — never set on AI actions. */
  isPreferred?: boolean;
  command: { id: string; arguments: unknown[] };
}

/** Command ids registered by {@link registerIacgenieCodeActions}. */
export const COMMAND_RUN_DETERMINISTIC_FIX = 'iacgenie.runDeterministicFix';
export const COMMAND_FIX_WITH_AI = 'iacgenie.fixWithAI';
export const COMMAND_SHOW_STAGE_LOG = 'iacgenie.showStageLog';
export const COMMAND_JUMP_TO_NEXT_ERROR = 'iacgenie.jumpToNextError';

const truncate = (text: string, max: number): string =>
  text.length > max ? `${text.slice(0, Math.max(0, max - 1))}\u2026` : text;

/**
 * PURE — unit-testable without the Monaco runtime.
 *
 * Contract:
 *  1. Deterministic fixes from `handlers.getDeterministicFixes(languageId,
 *     markers)` — the ONLY actions that may carry `isPreferred: true`.
 *  2. One `Fix with AI: <message>` action PER marker, at every severity,
 *     never preferred, raw message embedded verbatim (title truncated at 60).
 *  3. `Show stage log` + `Jump to next error` whenever markers exist.
 *  4. `handlers === null` or no usable markers → `[]`. Malformed marker
 *     entries are tolerated (dropped), never thrown on.
 */
export function buildQuickFixActions(
  languageId: string,
  markers: IMarkerData[] | null | undefined,
  handlers: CodeActionHandlers | null
): QuickFixAction[] {
  if (!handlers || !Array.isArray(markers)) return [];
  const usable = markers.filter(
    (marker): marker is IMarkerData => !!marker && typeof marker === 'object'
  );
  if (usable.length === 0) return [];

  const actions: QuickFixAction[] = [];

  // 1. Deterministic fixes — the only preferred candidates. A throwing handler
  //    degrades to "no deterministic fix"; the lightbulb must never explode.
  let fixes: DeterministicFix[] = [];
  try {
    const provided = handlers.getDeterministicFixes(languageId, usable);
    if (Array.isArray(provided)) fixes = provided;
  } catch {
    fixes = [];
  }
  for (const fix of fixes) {
    if (!fix || typeof fix.title !== 'string' || !fix.title.trim()) continue;
    actions.push({
      title: fix.title,
      isPreferred: true,
      command: { id: COMMAND_RUN_DETERMINISTIC_FIX, arguments: [languageId, fix.title, usable] },
    });
  }

  // 2. Per-marker AI fix — every severity, never preferred, never auto-applied.
  for (const marker of usable) {
    const message = typeof marker.message === 'string' ? marker.message : '';
    actions.push({
      title: `Fix with AI: ${truncate(message, 60)}`,
      command: { id: COMMAND_FIX_WITH_AI, arguments: [message, marker] },
    });
  }

  // 3. Navigation.
  actions.push({ title: 'Show stage log', command: { id: COMMAND_SHOW_STAGE_LOG, arguments: [] } });
  actions.push({
    title: 'Jump to next error',
    command: { id: COMMAND_JUMP_TO_NEXT_ERROR, arguments: [] },
  });

  return actions;
}

// ---------------------------------------------------------------------------
// Registration (module scope, like languages/themes — see MonacoWorkspacePanel)
// ---------------------------------------------------------------------------

/** Handlers are read LAZILY at invocation time → StrictMode/HMR-safe. */
let handlers: CodeActionHandlers | null = null;
let registered = false;

/** Inject (or clear, on unmount) the host callbacks. */
export function setCodeActionHandlers(next: CodeActionHandlers | null): void {
  handlers = next;
}

const toMonacoAction = (action: QuickFixAction): monaco.languages.CodeAction => ({
  title: action.title,
  ...(action.isPreferred ? { isPreferred: true } : {}),
  command: { id: action.command.id, title: action.title, arguments: action.command.arguments },
});

/**
 * Idempotent module-scope registration (same rationale as registerHCLLanguage:
 * once per chunk lifetime is enough). Both the provider and the command bus
 * degrade gracefully when the API surface is absent (test stubs, exotic
 * bundles) — registration then simply does not happen and can be retried.
 */
export function registerIacgenieCodeActions(): void {
  if (registered) return;

  const languagesApi = monaco.languages as {
    registerCodeActionProvider?: typeof monaco.languages.registerCodeActionProvider;
  };
  if (typeof languagesApi.registerCodeActionProvider !== 'function') return;
  registered = true;

  languagesApi.registerCodeActionProvider(['hcl', 'ruby', 'chef', 'puppet', 'ansible', 'yaml'], {
    provideCodeActions: (model, _range, context) => {
      const languageId =
        model && typeof model.getLanguageId === 'function' ? model.getLanguageId() : '';
      const actions = buildQuickFixActions(languageId, context?.markers ?? [], handlers);
      return { actions: actions.map(toMonacoAction), dispose() {} };
    },
  });

  const editorApi = monaco.editor as { registerCommand?: typeof monaco.editor.registerCommand };
  if (typeof editorApi.registerCommand !== 'function') return;

  // Commands route back into the lazily-read handlers; a cleared handler set
  // makes every command a no-op rather than an error.
  editorApi.registerCommand(
    COMMAND_RUN_DETERMINISTIC_FIX,
    (languageId: string, title: string, markers: IMarkerData[]) => {
      const active = handlers;
      if (!active) return;
      const safeMarkers = Array.isArray(markers) ? markers : [];
      let fixes: DeterministicFix[] = [];
      try {
        const provided = active.getDeterministicFixes(String(languageId ?? ''), safeMarkers);
        if (Array.isArray(provided)) fixes = provided;
      } catch {
        fixes = [];
      }
      const fix = fixes.find((candidate) => candidate && candidate.title === title);
      if (fix) void fix.run(safeMarkers);
    }
  );
  editorApi.registerCommand(COMMAND_FIX_WITH_AI, (message: string, marker: IMarkerData) => {
    if (!handlers || !marker || typeof marker !== 'object') return;
    handlers.onFixWithAI(typeof message === 'string' ? message : '', marker);
  });
  editorApi.registerCommand(COMMAND_SHOW_STAGE_LOG, () => {
    handlers?.onShowStageLog();
  });
  editorApi.registerCommand(COMMAND_JUMP_TO_NEXT_ERROR, () => {
    handlers?.onJumpToNextError();
  });
}
