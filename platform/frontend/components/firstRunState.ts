// SPDX-License-Identifier: MPL-2.0
/**
 * First-run onboarding state — EVOLUTION-PLAN §5 U1.1.
 *
 * Storage shape (localStorage[`iacgenie.firstrun.completed.v1`]):
 *   { "completedAt": "<ISO>", "stepsDone": ["project", "connect-model", ...] }
 *
 * Honesty rules baked in here:
 *   - "dismissed" and "finished" are the SAME fact: closing the wizard stops
 *     nagging, but only the steps the user actually completed are remembered.
 *   - The wizard resurfaces automatically when there are no projects at all —
 *     a dismissed wizard is not a licence to strand a brand-new account.
 *   - Billing upsells stay hidden until a generation actually succeeded;
 *     unknown data hides them too (never fabricate success).
 */

export const FIRST_RUN_STORAGE_KEY = 'iacgenie.firstrun.completed.v1';

/** One-shot hand-off so the wizard can pre-fill the generator prompt. */
export const STARTER_PROMPT_STORAGE_KEY = 'iacgenie.generator.starterPrompt.v1';

export const STARTER_GENERATION_PROMPT =
  'Deploy a small production-ready web app: an ECS Fargate service behind an ALB, an RDS Postgres instance, and least-privilege IAM.';

export const FIRST_RUN_STEP_IDS = [
  'project',
  'connect-model',
  'first-generation',
  'optional-integrations',
] as const;

export type FirstRunStepId = (typeof FIRST_RUN_STEP_IDS)[number];

export interface FirstRunProgress {
  completedAt: string;
  stepsDone: string[];
}

const safeLocalStorage = (): Storage | null => {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return null;
    return window.localStorage;
  } catch {
    // Private-mode / sandboxed frames throw on property access.
    return null;
  }
};

/** Reads the persisted progress record; null when absent or corrupt. */
export function readFirstRunState(): FirstRunProgress | null {
  const storage = safeLocalStorage();
  if (!storage) return null;
  try {
    const raw = storage.getItem(FIRST_RUN_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return null;
    const stepsDone = Array.isArray(parsed.stepsDone)
      ? parsed.stepsDone.filter((step: unknown): step is string => typeof step === 'string')
      : [];
    const completedAt = typeof parsed.completedAt === 'string' ? parsed.completedAt : new Date().toISOString();
    return { completedAt, stepsDone };
  } catch {
    return null;
  }
}

export function isFirstRunCompleted(): boolean {
  return readFirstRunState() !== null;
}

export function getCompletedSteps(): string[] {
  return readFirstRunState()?.stepsDone ?? [];
}

/** Writes the dismissal record. Idempotent; merges newly finished steps. */
export function markFirstRunCompleted(stepsDone: string[] = []): FirstRunProgress {
  const previous = readFirstRunState();
  const merged = Array.from(new Set([...(previous?.stepsDone ?? []), ...stepsDone]));
  const progress: FirstRunProgress = {
    completedAt: previous?.completedAt || new Date().toISOString(),
    stepsDone: merged,
  };
  const storage = safeLocalStorage();
  try {
    storage?.setItem(FIRST_RUN_STORAGE_KEY, JSON.stringify(progress));
  } catch {
    // Quota/private mode: the wizard still behaves correctly for this session.
  }
  return progress;
}

/** Records incremental progress WITHOUT marking the whole flow dismissed. */
export function recordFirstRunStep(step: FirstRunStepId | string): FirstRunProgress {
  const previous = readFirstRunState();
  const stepsDone = Array.from(new Set([...(previous?.stepsDone ?? []), step]));
  const progress: FirstRunProgress = {
    completedAt: previous?.completedAt || new Date().toISOString(),
    stepsDone,
  };
  const storage = safeLocalStorage();
  try {
    storage?.setItem(FIRST_RUN_STORAGE_KEY, JSON.stringify(progress));
  } catch {
    /* non-fatal */
  }
  return progress;
}

/** Clears the record so the tour shows again (support/debug affordance). */
export function resetFirstRun(): void {
  const storage = safeLocalStorage();
  try {
    storage?.removeItem(FIRST_RUN_STORAGE_KEY);
  } catch {
    /* non-fatal */
  }
}

/**
 * Auto-open rule: brand-new accounts (no projects at all) that never dismissed
 * the tour. `hasProjects === null` means "we do not know yet" -> do not open.
 */
export function shouldAutoOpenFirstRun(hasProjects: boolean | null): boolean {
  if (hasProjects === null || hasProjects === undefined) return false;
  if (hasProjects) return false;
  return !isFirstRunCompleted();
}

const SUCCESS_STATUSES = new Set(['completed', 'success', 'succeeded']);

/** True when at least one generation reached a terminal success. */
export function hasSuccessfulGeneration(generations?: readonly { status?: string | null }[] | null): boolean {
  if (!Array.isArray(generations)) return false;
  return generations.some((generation) =>
    SUCCESS_STATUSES.has(String(generation?.status || '').toLowerCase())
  );
}

/**
 * Billing-upsell visibility. `undefined`/`null` (still loading, request failed,
 * no project selected) HIDES the pitch — honest suppression beats guessing.
 */
export function shouldShowBillingUpsell(
  generations?: readonly { status?: string | null }[] | null
): boolean {
  if (generations === undefined || generations === null) return false;
  return hasSuccessfulGeneration(generations);
}

/** Stashes the wizard's starter prompt for the generator (one-shot read). */
export function setStarterPrompt(prompt: string): void {
  const storage = safeLocalStorage();
  try {
    storage?.setItem(STARTER_PROMPT_STORAGE_KEY, prompt);
  } catch {
    /* non-fatal */
  }
}

/** Consumes a stashed starter prompt exactly once. */
export function takeStarterPrompt(): string | null {
  const storage = safeLocalStorage();
  if (!storage) return null;
  try {
    const value = storage.getItem(STARTER_PROMPT_STORAGE_KEY);
    if (!value) return null;
    storage.removeItem(STARTER_PROMPT_STORAGE_KEY);
    return value;
  } catch {
    return null;
  }
}
