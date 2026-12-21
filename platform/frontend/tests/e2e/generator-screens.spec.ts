/**
 * Playwright E2E capture of the /generator flow — kanban task t_b35c778b.
 *
 * PURPOSE
 * -------
 * Drives the full generator journey (prompt -> clarify -> human review ->
 * generating -> results) against a live stack and captures exactly six PNG
 * screenshots into GENIE_E2E_OUTPUT_DIR, one per screen:
 *
 *   01_landing_suggestions.png            Generator landing with the prompt textbox filled ('vpc')
 *                                         and the static suggestion dropdown visible.
 *   02_clarify_chat_progress.png          Clarify chat phase: 'Refining your infrastructure…'
 *                                         heading plus the clarification progress bar.
 *   03_review_card_spec_diagram_approve.png Human Review Required card with the design-review
 *                                         panel and async architecture diagram rendered.
 *   04_generating_terminal_expanded.png   Generation running; docked agent terminal auto-expanded
 *                                         showing the log stream.
 *   05_generating_terminal_collapsed.png  Same phase with the terminal dock toggled collapsed.
 *   06_post_approve_results.png            'Generation Complete' results view with Deploy Now.
 *
 * Screens are NEVER faked or silently skipped: every attempt updates
 * <outputDir>/genie_e2e_manifest.json and any failure writes a self-contained
 * <outputDir>/genie_e2e_failure_<screenKey>.json record before rethrowing.
 *
 * ENV VARS (contract)
 * -------------------
 *   GENIE_E2E_BASE_URL           Target base URL (default http://127.0.0.1:3002, the docker-stack
 *                                frontend; use http://localhost:5173 for vite dev).
 *   GENIE_E2E_OUTPUT_DIR         Artifact directory (default ~/.hermes/cache/scratch/genie_e2e).
 *                                '~' is expanded via os.homedir(), never by the shell.
 *   GENIE_E2E_STORAGE_STATE      Optional path to a Playwright storageState JSON. When set AND the
 *                                file exists, playwright.config.ts applies it and login is skipped.
 *   GENIE_E2E_EMAIL              Sign-in email used by the in-spec login fallback. The seeded dev
 *                                user is documented in scripts/seed-dev-data.sh at the repo root.
 *   GENIE_E2E_PASSWORD           Sign-in password for the same (NEVER hardcode credentials here).
 *   GENIE_E2E_MAX_CLARIFY_ROUNDS Max clarify answer rounds before failing (default 6).
 *   GENIE_E2E_CLARIFY_ANSWER     Text answered to each clarify question
 *                                (default 'Proceed with sensible defaults.').
 *   GENIE_E2E_SKIP_CLARIFY       '1' -> click 'Skip clarification questions and continue' once
 *                                instead of answering rounds.
 *   GENIE_E2E_DIAGRAM_TIMEOUT_MS Wait for the async architecture diagram after HUMAN_REVIEW
 *                                (default 120000).
 *   GENIE_E2E_TEST_TIMEOUT_MS    Overall Playwright test timeout (consumed by playwright.config.ts).
 *
 * RUN
 * ---
 *   cd platform/frontend && npx playwright test
 *
 * SELECTORS below are traced 1:1 to component source: PromptCanvas.tsx,
 * ConversationalClarifyAgent.tsx, DesignReviewPanel.tsx / InlineReviewPanel.tsx,
 * InterruptOverlay.tsx, UnifiedAgentLog.tsx, GeneratingPlaceholder.tsx,
 * GeneratorUI.tsx, SignInPage.tsx. Do not invent alternatives.
 */
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import { test, expect } from '@playwright/test';
import type { Locator } from '@playwright/test';

const BASE_URL: string = process.env.GENIE_E2E_BASE_URL ?? 'http://127.0.0.1:3002';

function resolveOutputDir(): string {
  const configured: string | undefined = process.env.GENIE_E2E_OUTPUT_DIR;
  if (configured !== undefined && configured.length > 0) {
    return configured.startsWith('~') ? path.join(os.homedir(), configured.slice(1)) : configured;
  }
  return path.join(os.homedir(), '.hermes', 'cache', 'scratch', 'genie_e2e');
}

const OUTPUT_DIR: string = resolveOutputDir();

const STORAGE_STATE: string | undefined = process.env.GENIE_E2E_STORAGE_STATE;
const EMAIL: string | undefined = process.env.GENIE_E2E_EMAIL;
const PASSWORD: string | undefined = process.env.GENIE_E2E_PASSWORD;
const MAX_CLARIFY_ROUNDS: number = Number(process.env.GENIE_E2E_MAX_CLARIFY_ROUNDS ?? 6);
const CLARIFY_ANSWER: string =
  process.env.GENIE_E2E_CLARIFY_ANSWER ?? 'Proceed with sensible defaults.';
const SKIP_CLARIFY: boolean = process.env.GENIE_E2E_SKIP_CLARIFY === '1';
const DIAGRAM_TIMEOUT_MS: number = Number(process.env.GENIE_E2E_DIAGRAM_TIMEOUT_MS ?? 120000);

/** Generous wait for the clarify/review phase transition after submit. */
const PHASE_TIMEOUT_MS: number = 120000;

const SCREEN_NAMES: readonly string[] = [
  '01_landing_suggestions.png',
  '02_clarify_chat_progress.png',
  '03_review_card_spec_diagram_approve.png',
  '04_generating_terminal_expanded.png',
  '05_generating_terminal_collapsed.png',
  '06_post_approve_results.png',
];

type ScreenStatus = 'produced' | 'failed' | 'not_attempted';

interface ScreenEntry {
  name: string;
  status: ScreenStatus;
  path?: string;
  sizeBytes?: number;
  error?: string;
}

interface Manifest {
  baseUrl: string;
  startedAt: string;
  finishedAt: string;
  durationMs: number;
  screens: ScreenEntry[];
}

interface FailureRecordInput {
  screen: string;
  waitedOn: string;
  timeoutMs: number;
  error: string;
}

interface FailureRecord extends FailureRecordInput {
  consoleErrors: string[];
  failedRequests: string[];
}

test('capture six generator screens', async ({ page }) => {
  const startedAtMs: number = Date.now();
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });

  // ---------------------------------------------------------------------
  // Step 0 — instrumentation: attach collectors BEFORE any navigation so
  // every console error / failed request feeds the failure records.
  // ---------------------------------------------------------------------
  const consoleErrors: string[] = [];
  const failedRequests: string[] = [];
  page.on('console', (msg) => {
    if (msg.type() === 'error' && consoleErrors.length < 50) {
      consoleErrors.push(`${new Date().toISOString()} ${msg.text()}`);
    }
  });
  page.on('response', (res) => {
    if (res.status() >= 400) {
      failedRequests.push(`${res.request().method()} ${res.url()} ${res.status()}`);
    }
  });
  page.on('requestfailed', (req) => {
    failedRequests.push(`${req.method()} ${req.url()} ${req.failure()?.errorText ?? 'request failed'}`);
  });

  const manifestPath: string = path.join(OUTPUT_DIR, 'genie_e2e_manifest.json');
  const manifest: Manifest = {
    baseUrl: BASE_URL,
    startedAt: new Date(startedAtMs).toISOString(),
    finishedAt: '',
    durationMs: 0,
    screens: SCREEN_NAMES.map((name): ScreenEntry => ({ name, status: 'not_attempted' })),
  };
  const writeManifest = (): void => {
    manifest.finishedAt = new Date().toISOString();
    manifest.durationMs = Date.now() - startedAtMs;
    fs.writeFileSync(manifestPath, JSON.stringify(manifest, null, 2), 'utf8');
  };

  /** Screen key currently being attempted (used to attribute failures). */
  let currentScreen: string = 'auth';
  /** Set once failAndThrow has written a record, so the catch clause below
   *  never double-records an already-attributed failure. */
  let failureRecorded: boolean = false;

  const recordFailure = (record: FailureRecordInput): void => {
    const payload: FailureRecord = {
      ...record,
      consoleErrors: [...consoleErrors],
      failedRequests: [...failedRequests],
    };
    fs.writeFileSync(
      path.join(OUTPUT_DIR, `genie_e2e_failure_${record.screen}.json`),
      JSON.stringify(payload, null, 2),
      'utf8',
    );
  };

  /** Write failure artifacts, mark the manifest entry failed, then rethrow. */
  const failAndThrow = (
    screen: string,
    waitedOn: string,
    timeoutMs: number,
    error: string,
  ): never => {
    const entry: ScreenEntry | undefined = manifest.screens.find(
      (s): boolean => s.name === `${screen}.png`,
    );
    if (entry !== undefined) {
      entry.status = 'failed';
      entry.error = error;
    }
    failureRecorded = true;
    recordFailure({ screen, waitedOn, timeoutMs, error });
    writeManifest();
    throw new Error(`[${screen}] waited on ${waitedOn} (${timeoutMs}ms): ${error}`);
  };

  /** Screenshot a screen, update its manifest entry, return absolute path. */
  const captureScreen = async (screenName: string): Promise<string> => {
    fs.mkdirSync(OUTPUT_DIR, { recursive: true });
    const target: string = path.join(OUTPUT_DIR, screenName);
    await page.screenshot({ path: target, type: 'png', fullPage: false });
    const sizeBytes: number = fs.statSync(target).size;
    const entry: ScreenEntry | undefined = manifest.screens.find(
      (s): boolean => s.name === screenName,
    );
    if (entry !== undefined) {
      entry.status = 'produced';
      entry.path = target;
      entry.sizeBytes = sizeBytes;
    }
    writeManifest();
    return target;
  };

  /** web-first wait wrapper that turns timeouts into honest failure records. */
  const waitForVisible = async (
    locator: Locator,
    description: string,
    timeoutMs: number,
  ): Promise<void> => {
    try {
      await locator.waitFor({ state: 'visible', timeout: timeoutMs });
    } catch (err: unknown) {
      failAndThrow(
        currentScreen,
        description,
        timeoutMs,
        err instanceof Error ? err.message : String(err),
      );
    }
  };

  try {
    // -------------------------------------------------------------------
    // Selectors — every one traced to real component source (see header).
    // -------------------------------------------------------------------
    const promptTextbox = page.getByRole('textbox', { name: 'Infrastructure prompt' });
    const suggestionsListbox = page.locator('#prompt-suggestions-listbox');
    const firstSuggestion = suggestionsListbox.locator('[role="option"]');
    const generateButton = page.getByTestId('generator-submit-button');
    const clarifyHeading = page.getByRole('heading', { name: 'Refining your infrastructure\u2026' });
    const clarifyProgress = page.locator('[role="progressbar"][aria-label="Clarification progress"]');
    const clarifyInput = page.locator('#clarify-input');
    const sendAnswerButton = page.getByRole('button', { name: 'Send Answer' });
    const skipClarifyButton = page.getByRole('button', {
      name: 'Skip clarification questions and continue',
    });
    const reviewHeading = page.getByRole('heading', { level: 2, name: 'Human Review Required' });
    const designReviewPanel = page.getByTestId('design-review-panel');
    const diagramFrame = page.getByTestId('diagram-preview-frame');
    const approveButton = page.getByRole('button', { name: 'Approve & Continue' });
    const terminalToggle = page.locator('button[aria-controls="agent-log-body"]');
    const agentLogBody = page.locator('#agent-log-body');
    const generatingPlaceholder = page.getByText('Generating Infrastructure Code');
    const completeHeading = page.getByRole('heading', { level: 2, name: 'Generation Complete' });
    // T6: the filled "Deploy Now" banner button moved into the IDE ribbon
    // overflow menu ("Deploy…" item opens the inline deploy-confirm panel).
    const ribbonOverflowTrigger = page.getByTestId('ribbon-overflow-trigger');
    const ribbonDeployItem = page.getByTestId('ribbon-deploy-item');
    const deployConfirmPanel = page.getByTestId('deploy-confirm-panel');
    const signinPage = page.getByTestId('signin-page');
    const signinEmailInput = page.getByTestId('signin-email-input');
    const signinPasswordInput = page.getByTestId('signin-password-input');
    const signinSubmitButton = page.getByTestId('signin-submit-button');

    // -------------------------------------------------------------------
    // Step 1 — auth: storageState or in-spec credential login.
    // -------------------------------------------------------------------
    currentScreen = 'auth';
    if (STORAGE_STATE === undefined || STORAGE_STATE.length === 0) {
      if (EMAIL !== undefined && PASSWORD !== undefined) {
        await page.goto('/signin');
        await signinEmailInput.fill(EMAIL);
        await signinPasswordInput.fill(PASSWORD);
        await signinSubmitButton.click();
        await expect(signinPage).toBeHidden({ timeout: 30000 });
        await page.goto('/generator');
      } else {
        const missing: string[] = [];
        if (EMAIL === undefined) missing.push('GENIE_E2E_EMAIL');
        if (PASSWORD === undefined) missing.push('GENIE_E2E_PASSWORD');
        failAndThrow(
          'auth',
          'storageState or credentials configuration',
          0,
          `Cannot authenticate: missing env var(s) ${missing.join(', ')}. ` +
            'Set GENIE_E2E_STORAGE_STATE (Playwright storageState JSON) or both ' +
            'GENIE_E2E_EMAIL and GENIE_E2E_PASSWORD (seeded dev user is documented in ' +
            'scripts/seed-dev-data.sh).',
        );
      }
    } else {
      await page.goto('/generator');
      if (new URL(page.url()).pathname.startsWith('/signin')) {
        failAndThrow(
          'auth',
          '/generator route after applying storageState',
          0,
          'Stale storageState: /generator redirected to /signin. Regenerate GENIE_E2E_STORAGE_STATE.',
        );
      }
    }
    await waitForVisible(promptTextbox, 'prompt textbox (textbox "Infrastructure prompt")', 30000);

    // -------------------------------------------------------------------
    // Step 2 — screen 01: landing with prompt + suggestion dropdown.
    // 'vpc' matches the frozen static suggestion catalog locally, so this
    // stays deterministic even if the LLM suggestion endpoint is degraded.
    // -------------------------------------------------------------------
    currentScreen = '01_landing_suggestions';
    await promptTextbox.fill('vpc');
    await waitForVisible(
      suggestionsListbox,
      'prompt suggestions listbox (#prompt-suggestions-listbox)',
      30000,
    );
    await waitForVisible(
      firstSuggestion,
      'first suggestion option (#prompt-suggestions-listbox [role="option"])',
      30000,
    );
    await captureScreen('01_landing_suggestions.png');

    // -------------------------------------------------------------------
    // Step 3 — submit and race the clarify vs. review phase transitions.
    // No fixed sleeps: two locator waits raced via Promise.race.
    // -------------------------------------------------------------------
    currentScreen = '02_clarify_chat_progress';
    await generateButton.click();
    const clarifyOutcome: Promise<'clarify' | 'timeout'> = clarifyHeading
      .waitFor({ state: 'visible', timeout: PHASE_TIMEOUT_MS })
      .then((): 'clarify' => 'clarify')
      .catch((): 'timeout' => 'timeout');
    const reviewOutcome: Promise<'review' | 'timeout'> = reviewHeading
      .waitFor({ state: 'visible', timeout: PHASE_TIMEOUT_MS })
      .then((): 'review' => 'review')
      .catch((): 'timeout' => 'timeout');
    const phase: 'clarify' | 'review' | 'timeout' = await Promise.race([
      clarifyOutcome,
      reviewOutcome,
    ]);
    if (phase !== 'clarify') {
      // Honest failure for screen 02 — never fabricate a screenshot.
      failAndThrow(
        '02_clarify_chat_progress',
        'clarify chat heading within 120000ms',
        PHASE_TIMEOUT_MS,
        phase === 'review'
          ? 'pipeline transitioned straight to HUMAN_REVIEW'
          : 'neither the clarify chat heading nor the review heading appeared within 120000ms',
      );
    }
    await waitForVisible(
      clarifyProgress,
      'clarification progress bar ([role="progressbar"][aria-label="Clarification progress"])',
      30000,
    );
    await captureScreen('02_clarify_chat_progress.png');

    if (SKIP_CLARIFY) {
      await skipClarifyButton.click();
      await waitForVisible(
        reviewHeading,
        'human review heading after skipping clarification',
        PHASE_TIMEOUT_MS,
      );
    } else {
      let reviewed: boolean = false;
      for (let round = 0; round < MAX_CLARIFY_ROUNDS; round += 1) {
        await clarifyInput.fill(CLARIFY_ANSWER);
        await sendAnswerButton.click();
        // Race: next question accepted (Send Answer re-enabled) OR review gate.
        const roundOutcome: 'review' | 'answered' | undefined = await Promise.race([
          reviewHeading
            .waitFor({ state: 'visible', timeout: PHASE_TIMEOUT_MS })
            .then((): 'review' => 'review')
            .catch((): undefined => undefined),
          expect
            .poll(async (): Promise<boolean> => sendAnswerButton.isEnabled(), {
              timeout: PHASE_TIMEOUT_MS,
            })
            .toBe(true)
            .then((): 'answered' => 'answered')
            .catch((): undefined => undefined),
        ]);
        if (roundOutcome === 'review') {
          reviewed = true;
          break;
        }
        if (roundOutcome === undefined) {
          failAndThrow(
            '02_clarify_chat_progress',
            `review heading or re-enabled Send Answer within ${PHASE_TIMEOUT_MS}ms (round ${round + 1})`,
            PHASE_TIMEOUT_MS,
            'clarify loop stalled: neither the review gate appeared nor Send Answer re-enabled',
          );
        }
      }
      if (!reviewed) {
        failAndThrow(
          '02_clarify_chat_progress',
          `human review heading after ${MAX_CLARIFY_ROUNDS} clarify rounds`,
          PHASE_TIMEOUT_MS,
          `exhausted ${MAX_CLARIFY_ROUNDS} clarify rounds without reaching HUMAN_REVIEW`,
        );
      }
    }

    // -------------------------------------------------------------------
    // Step 4 — screen 03: human review card, spec + async diagram, approve.
    // -------------------------------------------------------------------
    currentScreen = '03_review_card_spec_diagram_approve';
    await waitForVisible(reviewHeading, 'review heading (h2 "Human Review Required")', 30000);
    await waitForVisible(
      designReviewPanel,
      'design review panel ([data-testid="design-review-panel"])',
      30000,
    );
    // The architecture diagram arrives asynchronously after HUMAN_REVIEW.
    await waitForVisible(
      diagramFrame,
      'diagram preview frame ([data-testid="diagram-preview-frame"])',
      DIAGRAM_TIMEOUT_MS,
    );
    await expect(approveButton).toBeEnabled();
    await captureScreen('03_review_card_spec_diagram_approve.png');

    // -------------------------------------------------------------------
    // Step 5 — screen 04: approve; docked terminal auto-expands while
    // generating. NEVER click 'Abort Pipeline'.
    // -------------------------------------------------------------------
    currentScreen = '04_generating_terminal_expanded';
    await approveButton.click();
    await waitForVisible(
      generatingPlaceholder,
      'generating placeholder text ("Generating Infrastructure Code")',
      60000,
    );
    await expect(terminalToggle).toHaveAttribute('aria-expanded', 'true', { timeout: 30000 });
    await waitForVisible(agentLogBody, 'agent log body (#agent-log-body)', 30000);
    await captureScreen('04_generating_terminal_expanded.png');

    // -------------------------------------------------------------------
    // Step 6 — screen 05: collapse the terminal dock.
    // -------------------------------------------------------------------
    currentScreen = '05_generating_terminal_collapsed';
    await terminalToggle.click();
    await expect(terminalToggle).toHaveAttribute('aria-expanded', 'false');
    await captureScreen('05_generating_terminal_collapsed.png');

    // -------------------------------------------------------------------
    // Step 7 — screen 06: generation finished; results + Deploy Now.
    // -------------------------------------------------------------------
    currentScreen = '06_post_approve_results';
    await waitForVisible(
      completeHeading,
      'results heading (h2 "Generation Complete")',
      600000,
    );
    await waitForVisible(
      ribbonOverflowTrigger,
      'ribbon overflow trigger ([data-testid="ribbon-overflow-trigger"])',
      30000,
    );
    // Reach Deploy through the ribbon overflow, exactly like an operator would.
    await ribbonOverflowTrigger.click();
    await waitForVisible(
      ribbonDeployItem,
      'ribbon Deploy… item ([data-testid="ribbon-deploy-item"])',
      10000,
    );
    await ribbonDeployItem.click();
    await waitForVisible(
      deployConfirmPanel,
      'deploy confirm panel ([data-testid="deploy-confirm-panel"])',
      30000,
    );
    await captureScreen('06_post_approve_results.png');
  } catch (err: unknown) {
    // Catch-all: ANY unexpected step failure (actionability timeout on
    // fill/click, navigation error, bare assertion miss) must still produce a
    // machine-readable failure record — never a silent skip. Errors already
    // routed through failAndThrow carry their own record and are rethrown as-is.
    if (!failureRecorded) {
      failAndThrow(
        currentScreen,
        'unexpected step failure (uncaught error during capture flow)',
        0,
        err instanceof Error ? `${err.name}: ${err.message}` : String(err),
      );
    }
    throw err;
  } finally {
    // The manifest ALWAYS reflects reality, success or failure.
    writeManifest();
  }
});
