// SPDX-License-Identifier: MPL-2.0
/**
 * T8 — loop integration for the bounded stage-fix review cycle.
 *
 * REAL MonacoWorkspacePanel + REAL useStageRuns/useTofuStages against a fake
 * fetch router: a failing validate stage → the editor lightbulb "Fix with AI" command POSTs
 * /api/tofu/{sid}/stage-fixes (body carries the buffer sha256) → the proposal
 * card renders → "Accept all hunks & re-run" applies the hunks ONCE
 * (/api/code/save called exactly once with the applied content) and AUTO re-runs
 * the stage exactly once → success closes the card; repeated failures walk the
 * attempt ladder to the capped hand-back (server-authoritative 409). The
 * reject path NEVER saves and NEVER re-runs — buffers stay untouched. T8:
 * Esc/backdrop/X CLOSE is a dismiss without deciding (no audit, proposal
 * stays pending); only the Reject button audits a refusal.
 *
 * Mock preamble copied from tests/MonacoWorkspacePanel.securityFix.test.tsx.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createHash, webcrypto } from 'node:crypto';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { RunbarState } from '../ui/MonacoWorkspacePanel';
import { COMMAND_FIX_WITH_AI } from '../ui/codeActions';
import type { GeneratedFile } from '../types';

// jsdom sometimes lacks crypto.subtle — bridge to Node's webcrypto when so.
if (!globalThis.crypto?.subtle) {
  Object.defineProperty(globalThis, 'crypto', {
    value: webcrypto,
    writable: true,
    configurable: true,
  });
}

const toastMock = vi.hoisted(() => {
  const success = vi.fn(() => '');
  const error = vi.fn(() => '');
  const loading = vi.fn(() => '');
  const dismiss = vi.fn();
  // T5: the panel's ribbon effect calls bare toast(msg, {icon}) on run edges,
  // so the mocked default export must be CALLABLE (not just a bag of spies).
  const api = Object.assign(vi.fn(() => ''), {
    success,
    error,
    loading,
    dismiss,
    custom: vi.fn(() => ''),
    remove: dismiss,
  });
  return { success, error, api };
});

vi.mock('react-hot-toast', () => ({ __esModule: true, default: toastMock.api }));

// Command-bus capture: the panel registers iacgenie.* commands at module load;
// the tests fire them exactly like the Monaco lightbulb would.
const commandMock = vi.hoisted(() => ({
  commands: new Map<string, (...args: unknown[]) => void>(),
}));

vi.mock('monaco-editor', () => ({
  __esModule: true,
  languages: {
    getLanguages: () => [],
    register: () => undefined,
    setMonarchTokensProvider: () => undefined,
    setLanguageConfiguration: () => undefined,
    registerCodeActionProvider: () => ({ dispose: () => undefined }),
  },
  editor: {
    registerCommand: (id: string, fn: (...args: unknown[]) => void) => {
      commandMock.commands.set(id, fn);
    },
    defineTheme: () => undefined,
    setModelMarkers: () => undefined,
    setTheme: () => undefined,
    getModel: () => null,
    getModels: () => [],
    createModel: () => ({
      getValue: () => '',
      setValue: () => undefined,
      dispose: () => undefined,
    }),
    createDiffEditor: () => ({
      dispose: () => undefined,
      setModel: () => undefined,
    }),
    setColorTheme: () => undefined,
  },
}));

vi.mock('@monaco-editor/react', async () => {
  const { createElement } = await import('react');
  const MonacoStub = () => createElement('div', { 'data-testid': 'monaco-stub' });
  return { __esModule: true, default: MonacoStub, DiffEditor: MonacoStub, loader: { config: vi.fn() } };
});

vi.mock('@/FileTree', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: ({ files }: { files: Array<{ name: string }> }) =>
      createElement(
        'div',
        { 'data-testid': 'file-tree-stub' },
        files.map((file) => createElement('span', { key: file.name }, file.name))
      ),
  };
});

vi.mock('@/workflowService', () => {
  const getFileContent = vi.fn(async () => '');
  return { __esModule: true, workflowService: { getFileContent }, default: { getFileContent } };
});

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const SID = 'sess-sf-1';
const TOKEN = 'test.jwt.token';

const OLD_CONTENT = [
  'resource "aws_s3_bucket" "b" {',
  '  acl = "public-read"',
  '}',
  '',
].join('\n');

const FIXED_CONTENT = [
  'resource "aws_s3_bucket" "b" {',
  '  acl = "private"',
  '  versioning { enabled = true }',
  '}',
  '',
].join('\n');

const MAIN_TF: GeneratedFile = { name: 'main.tf', language: 'hcl', content: OLD_CONTENT };

/**
 * Per-attempt hunks. Each one anchors on the buffer as it looks AFTER the
 * previous accepted round (the loop re-commissions with fresh server context,
 * so every proposal matches the CURRENT buffer — conflicts are unit-tested in
 * hunkApply.test.ts and would correctly abort a round here).
 */
const HUNK_TEXT_1 = [
  '@@ -1,3 +1,4 @@',
  ' resource "aws_s3_bucket" "b" {',
  '-  acl = "public-read"',
  '+  acl = "private"',
  '+  versioning { enabled = true }',
  ' }',
].join('\n');

const HUNK_TEXT_2 = [
  '@@ -3,2 +3,3 @@',
  '   versioning { enabled = true }',
  '+  # ai round 2',
  ' }',
].join('\n');

const HUNK_TEXT_3 = [
  '@@ -4,1 +4,2 @@',
  '   # ai round 2',
  '+  # ai round 3',
  ' }',
].join('\n');

const HUNK_TEXTS = [HUNK_TEXT_1, HUNK_TEXT_2, HUNK_TEXT_3];

const ERROR_LOG = 'main.tf:2: attribute "acl" should be "private" (public-read detected)';

const BASE_RESULT = {
  attempt: 1,
  stdout_tail: '',
  stderr_tail: '',
  diagnostics: [],
  artifacts: {},
  log_ref: `/workspace/sandboxes/_logs/${SID}/tofu_fmt.log`,
  session_id: SID,
  files_saved: 0,
};

const VALIDATE_FAIL_BODY = {
  ...BASE_RESULT,
  stage: 'validate',
  exit_code: 1,
  ok: false,
  stderr_tail: ERROR_LOG,
  duration_ms: 22,
};

const jsonResponse = (status: number, body: unknown): Promise<Response> => {
  const text = JSON.stringify(body);
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    headers: { get: (name: string) => (name.toLowerCase() === 'retry-after' ? '30' : null) },
    json: () => Promise.resolve(body),
    text: () => Promise.resolve(text),
  }) as unknown as Promise<Response>;
};

interface CallRecord {
  url: string;
  method: string;
  body?: any;
}

interface Scenario {
  /** Whether POST /validate answers ok (false ⇒ the stage keeps failing). */
  validateOk: boolean;
}

const proposalBody = (attempt: number) => ({
  proposal_id: `sf-${attempt}`,
  hunks: [{ file: 'main.tf', hunk_text: HUNK_TEXTS[attempt - 1] ?? HUNK_TEXT_1, base_sha: 'sha-base' }],
  attempt,
  max_attempts: 3,
});

const route = (url: string, method: string, scenario: Scenario, calls: CallRecord[]): Promise<Response> => {
  if (method === 'POST' && url.includes('/api/code/save')) {
    return jsonResponse(200, {});
  }

  const marker = url.indexOf('/api/tofu/');
  if (marker >= 0) {
    const path = url.slice(marker);

    // T8 — the stage-fix commissioning endpoint.
    if (method === 'POST' && path.endsWith('/stage-fixes')) {
      const attempt = typeof calls[calls.length - 1]?.body?.attempt === 'number'
        ? calls[calls.length - 1]!.body.attempt
        : 1;
      // SERVER-AUTHORITATIVE cap: anything past 3 is refused with the 409 code.
      if (attempt > 3) {
        return jsonResponse(409, {
          detail: { code: 'STAGE_FIX_ATTEMPT_CAP_EXCEEDED', message: 'attempt cap reached' },
        });
      }
      return jsonResponse(200, proposalBody(attempt));
    }

    if (method === 'GET' && path.endsWith('/status')) {
      return jsonResponse(200, {
        session_id: SID,
        workspace_exists: true,
        file_count: 1,
        files: ['main.tf'],
        runs: [],
        snapshots: [],
        last_stage: null,
        runner: { workspace_root: '/workspace/sandboxes', max_concurrency: 4 },
      });
    }
    if (method === 'GET' && path.endsWith('/plan')) {
      return jsonResponse(404, { detail: 'No plan recorded for this session.' });
    }
    if (/\/sim-[a-z-]+\/?$/.test(path)) return jsonResponse(404, { detail: 'not found' });

    const stage = /(fmt|init|validate|security|plan|apply)$/.exec(path)?.[1];
    if (stage === 'validate') {
      return scenario.validateOk
        ? jsonResponse(200, { ...BASE_RESULT, stage: 'validate', exit_code: 0, ok: true, duration_ms: 31 })
        : jsonResponse(200, VALIDATE_FAIL_BODY);
    }
    if (stage) {
      return jsonResponse(200, { ...BASE_RESULT, stage, exit_code: 0, ok: true, duration_ms: 20 });
    }
  }

  return jsonResponse(200, {});
};

const installFetch = (scenario: Scenario): CallRecord[] => {
  const calls: CallRecord[] = [];
  const impl = vi.fn((input: unknown, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : String(input);
    const method = (init?.method || 'GET').toUpperCase();
    let body: any;
    try {
      body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
    } catch {
      body = undefined;
    }
    calls.push({ url, method, body });
    return route(url, method, scenario, calls);
  });
  vi.stubGlobal('fetch', impl);
  return calls;
};

const callsTo = (calls: CallRecord[], needle: string, method?: string) =>
  calls.filter((call) => call.url.includes(needle) && (!method || call.method === method));

// ---------------------------------------------------------------------------
// Rendering + stage-rail helpers (mirrored from securityFix.test.tsx)
// ---------------------------------------------------------------------------

const onAddLog = vi.fn();
const onRunbar = vi.fn();
let stageNonce = 0;

const panelJsx = (runStageRequest?: { stageId: string; nonce: number }) => (
  <MonacoWorkspacePanel
    workspaceId={SID}
    files={[MAIN_TF]}
    selectedFile={MAIN_TF}
    onFileSelect={vi.fn()}
    onAddLog={onAddLog}
    onRunbarStateChange={onRunbar}
    {...(runStageRequest ? { runStageRequest } : {})}
  />
);

const renderPanel = () => {
  stageNonce = 0;
  return render(panelJsx());
};

/** Drive one stage through the T8 runStageRequest seam; await its verdict. */
const runStageViaSeam = async (
  rerender: (ui: React.ReactElement) => void,
  stageId: string,
  expectedStatus = 'success'
) => {
  stageNonce += 1;
  rerender(panelJsx({ stageId, nonce: stageNonce }));
  await waitFor(() => {
    const last = onRunbar.mock.calls.at(-1)?.[0] as RunbarState | undefined;
    expect(last?.stageStates[stageId]?.status).toBe(expectedStatus);
  }, { timeout: 4000 });
};

const failValidateAndWait = async (rerender: (ui: React.ReactElement) => void) => {
  await runStageViaSeam(rerender, 'validate', 'failed');
};

const runFormatAndInit = async (rerender: (ui: React.ReactElement) => void) => {
  await runStageViaSeam(rerender, 'format');
  await runStageViaSeam(rerender, 'init');
};

/** T10: commission "Fix with AI" through the editor lightbulb command bus. */
const fireFixWithAi = () => {
  const cmd = commandMock.commands.get(COMMAND_FIX_WITH_AI);
  if (!cmd) throw new Error('iacgenie.fixWithAI command was never registered');
  act(() => {
    cmd(ERROR_LOG, {
      severity: 8,
      message: ERROR_LOG,
      startLineNumber: 2,
      startColumn: 1,
    });
  });
};

const logMessages = (): string[] =>
  onAddLog.mock.calls.map((call) => String(call[0]?.message ?? ''));

beforeEach(() => {
  onAddLog.mockClear();
  localStorage.setItem('iacgenie_token', TOKEN);
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('MonacoWorkspacePanel — T8 stage-fix loop (save-once + runStage-once)', () => {
  it('happy path: Fix with AI → proposal → Accept all → save ONCE + re-run ONCE → card closes', async () => {
    const scenario: Scenario = { validateOk: false };
    const calls = installFetch(scenario);
    const { rerender } = renderPanel();

    await runFormatAndInit(rerender);
    await failValidateAndWait(rerender);

    const beforeFixAi = callsTo(calls, '/api/tofu/', 'POST').filter(
      (c) => c.url.includes('/validate')
    ).length;

    fireFixWithAi();

    // Proposal card renders with the attempt chip and the correct POST body.
    await screen.findByTestId('stagefix-card');
    expect(screen.getByTestId('stagefix-attempt-chip').textContent).toContain('1/3');
    const fixCalls = callsTo(calls, '/stage-fixes', 'POST');
    expect(fixCalls).toHaveLength(1);
    // error_log carries the verbatim stage failure (built by useTofuStages
    // from exit code + stderr tail) — it must contain the diagnostic.
    expect(fixCalls[0]!.body).toMatchObject({
      tool: 'tofu',
      stage: 'validate',
      file_path: 'main.tf',
      content_sha256: createHash('sha256').update(OLD_CONTENT, 'utf8').digest('hex'),
      attempt: 1,
    });
    expect(String(fixCalls[0]!.body.error_log)).toContain(ERROR_LOG);

    // Selecting/deselecting hunks fires NOTHING mutating.
    expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(0);

    // Flip the backend so the auto re-run PASSES, then ACCEPT (the one click).
    scenario.validateOk = true;
    fireEvent.click(screen.getByTestId('stagefix-accept-all'));

    // save fired EXACTLY ONCE with the applied content.
    await waitFor(() => expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(1), { timeout: 4000 });
    const saveCall = callsTo(calls, '/api/code/save', 'POST')[0]!;
    expect(saveCall.body.filepath).toBe('main.tf');
    expect(saveCall.body.workspace_id).toBe(SID);
    expect(saveCall.body.content).toBe(FIXED_CONTENT);

    // The failed stage auto re-ran EXACTLY ONCE.
    await waitFor(() => {
      const validatePosts = callsTo(calls, '/api/tofu/', 'POST').filter((c) =>
        c.url.endsWith('/validate')
      ).length;
      expect(validatePosts).toBe(beforeFixAi + 1);
    }, { timeout: 4000 });

    // Success flips the rail chip to passed and closes the card.
    await waitFor(() => expect(screen.queryByTestId('stagefix-card')).toBeNull(), { timeout: 5000 });
    // No extra stage-fix POSTs happened during the accept round.
    expect(callsTo(calls, '/stage-fixes', 'POST')).toHaveLength(1);
    expect(logMessages().some((m) => m.includes('passed after the AI fix'))).toBe(true);
  }, 30000);

  it('repeated failures walk the attempt ladder to the capped hand-back (no further AI POSTs from the card)', async () => {
    const scenario: Scenario = { validateOk: false };
    const calls = installFetch(scenario);
    const { rerender } = renderPanel();

    await runFormatAndInit(rerender);
    await failValidateAndWait(rerender);
    fireFixWithAi();
    await screen.findByTestId('stagefix-card');

    // Attempt 1 → accept → re-run FAILS → reopened offers attempt 2.
    fireEvent.click(screen.getByTestId('stagefix-accept-all'));
    await waitFor(() => expect(screen.getByTestId('stagefix-try-again')).toBeTruthy(), { timeout: 5000 });
    expect(screen.getByTestId('stagefix-try-again').textContent).toContain('2/3');

    // Attempt 2.
    fireEvent.click(screen.getByTestId('stagefix-try-again'));
    await waitFor(
      () =>
        expect(
          (screen.getByTestId('stagefix-accept-all') as HTMLButtonElement).disabled
        ).toBe(false),
      { timeout: 5000 }
    );
    fireEvent.click(screen.getByTestId('stagefix-accept-all'));
    await waitFor(() => expect(screen.getByTestId('stagefix-try-again').textContent).toContain('3/3'), { timeout: 5000 });

    // Attempt 3.
    fireEvent.click(screen.getByTestId('stagefix-try-again'));
    await waitFor(
      () =>
        expect(
          (screen.getByTestId('stagefix-accept-all') as HTMLButtonElement).disabled
        ).toBe(false),
      { timeout: 5000 }
    );
    fireEvent.click(screen.getByTestId('stagefix-accept-all'));

    // Capped: honest hand-back, ZERO AI action buttons left on the card.
    await waitFor(() => expect(screen.getByTestId('stagefix-capped')).toBeTruthy(), { timeout: 5000 });
    expect(screen.getByTestId('stagefix-capped').textContent).toContain('AI could not fix this in 3 attempts');
    expect(screen.queryByTestId('stagefix-accept-all')).toBeNull();
    expect(screen.queryByTestId('stagefix-try-again')).toBeNull();

    // Three accept rounds ⇒ three saves, four validate POSTs (1 original + 3 re-runs).
    expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(3);
    const validatePosts = callsTo(calls, '/api/tofu/', 'POST').filter((c) => c.url.endsWith('/validate')).length;
    expect(validatePosts).toBe(4);
    // Exactly three commissioning POSTs (attempts 1..3) — the card itself never
    // POSTs again once capped.
    expect(callsTo(calls, '/stage-fixes', 'POST')).toHaveLength(3);

    // Server-authoritative enforcement: even a manual re-click gets the 409 cap
    // and renders the SAME hand-back (no client drift possible).
    fireFixWithAi();
    await waitFor(() => expect(screen.getByTestId('stagefix-capped')).toBeTruthy(), { timeout: 4000 });
    expect(callsTo(calls, '/stage-fixes', 'POST')).toHaveLength(4);
  }, 60000);

  it('reject path: save and re-run are NEVER called, buffers stay untouched', async () => {
    const scenario: Scenario = { validateOk: false };
    const calls = installFetch(scenario);
    const { rerender } = renderPanel();

    await runFormatAndInit(rerender);
    await failValidateAndWait(rerender);
    fireFixWithAi();
    await screen.findByTestId('stagefix-card');

    const validatePostsBefore = callsTo(calls, '/api/tofu/', 'POST').filter((c) =>
      c.url.endsWith('/validate')
    ).length;

    fireEvent.click(screen.getByTestId('stagefix-reject'));

    await waitFor(() => expect(screen.queryByTestId('stagefix-card')).toBeNull());
    expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(0);
    const validatePostsAfter = callsTo(calls, '/api/tofu/', 'POST').filter((c) =>
      c.url.endsWith('/validate')
    ).length;
    expect(validatePostsAfter).toBe(validatePostsBefore);
    // Buffer untouched: the original content was never rewritten anywhere.
    expect(MAIN_TF.content).toBe(OLD_CONTENT);
    expect(logMessages().some((m) => m.includes('rejected') && m.includes('buffer unchanged'))).toBe(true);
  }, 30000);

  it('Esc-close path: card dismisses WITHOUT deciding — no audit log, buffers untouched, still recoverable', async () => {
    const scenario: Scenario = { validateOk: false };
    const calls = installFetch(scenario);
    const { rerender } = renderPanel();

    await runFormatAndInit(rerender);
    await failValidateAndWait(rerender);
    fireFixWithAi();
    await screen.findByTestId('stagefix-card');

    const validatePostsBefore = callsTo(calls, '/api/tofu/', 'POST').filter((c) =>
      c.url.endsWith('/validate')
    ).length;

    // Esc = dismiss without deciding (T8 contract).
    fireEvent.keyDown(window, { key: 'Escape' });

    await waitFor(() => expect(screen.queryByTestId('stagefix-card')).toBeNull());
    // NO refusal audit on the close path.
    expect(logMessages().some((m) => m.includes('rejected'))).toBe(false);
    // Nothing mutated: zero saves, zero extra validate POSTs, buffer untouched.
    expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(0);
    const validatePostsAfter = callsTo(calls, '/api/tofu/', 'POST').filter((c) =>
      c.url.endsWith('/validate')
    ).length;
    expect(validatePostsAfter).toBe(validatePostsBefore);
    expect(MAIN_TF.content).toBe(OLD_CONTENT);

    // Recoverability: re-clicking Fix with AI commissions the loop again.
    fireFixWithAi();
    await screen.findByTestId('stagefix-card');
    expect(callsTo(calls, '/stage-fixes', 'POST').length).toBeGreaterThanOrEqual(2);
  }, 30000);
});
