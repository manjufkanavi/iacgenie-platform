// SPDX-License-Identifier: MPL-2.0
/**
 * P2c — mocked-API integration for the security "Fix with AI" loop.
 *
 * The REAL MonacoWorkspacePanel + REAL useTofuStages cooperate against a fake
 * global.fetch router: a failing security stage produces findings in the
 * Problems pane; clicking "Fix with AI" commissions a remediation proposal,
 * polls it (immediate first poll), opens the decision-mode RepairDiffModal and
 * either ACCEPTS (explicit /api/code/save flush + security re-run) or REJECTS
 * via the explicit footer button (buffers untouched). T8: modal CLOSE
 * (Esc/backdrop/X) is a dismiss WITHOUT deciding — no audit, proposal stays
 * pending. A drafting refusal (suppression_violation) surfaces as a
 * role="alert" without ever opening the diff modal.
 *
 * Mock preamble copied from tests/MonacoWorkspacePanel.tofuFlow.test.tsx.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { GeneratedFile } from '../types';

// ---------------------------------------------------------------------------
// Module mocks (factories are hoisted above the imports they protect)
// ---------------------------------------------------------------------------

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

/** monaco-editor: namespaces touched at import/mount time + diff preview calls. */
vi.mock('monaco-editor', () => ({
  __esModule: true,
  languages: {
    getLanguages: () => [],
    register: () => undefined,
    setMonarchTokensProvider: () => undefined,
    setLanguageConfiguration: () => undefined,
  },
  editor: {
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

const SID = 'sess-1';
const PROJECT_ID = 'proj-1';
const PROPOSAL_ID = 'prop-sec-1';
const TOKEN = 'test.jwt.token';

const OLD_CONTENT = 'resource "aws_s3_bucket" "b" { acl = "public-read" }\n';
const NEW_CONTENT = 'resource "aws_s3_bucket" "b" {\n  acl = "private"\n}\n';

const MAIN_TF: GeneratedFile = {
  name: 'main.tf',
  language: 'hcl',
  content: OLD_CONTENT,
};

const FINDINGS = [
  {
    scanner: 'checkov',
    check_id: 'CKV_AWS_20',
    severity: 'HIGH',
    file: 'main.tf',
    line: 1,
    message: 'S3 bucket is publicly read',
  },
];

const SECURITY_FAIL_BODY = {
  stage: 'security',
  verdict: 'fail',
  findings: FINDINGS,
  severity_counts: { HIGH: 1 },
  meta: {},
  warnings: [],
  reasons: [],
  session_id: SID,
  blocking: false,
};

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

const STAGE_RESULT: Record<string, Record<string, unknown>> = {
  fmt: { ...BASE_RESULT, stage: 'fmt', exit_code: 0, ok: true, duration_ms: 18 },
  init: { ...BASE_RESULT, stage: 'init', exit_code: 0, ok: true, duration_ms: 45 },
  validate: { ...BASE_RESULT, stage: 'validate', exit_code: 0, ok: true, duration_ms: 31 },
  security: SECURITY_FAIL_BODY,
  plan: { ...BASE_RESULT, stage: 'plan', exit_code: 0, ok: true, duration_ms: 121 },
  apply: { ...BASE_RESULT, stage: 'apply', exit_code: 0, ok: true, duration_ms: 900 },
};

const draftedProposal = (overrides: Record<string, unknown> = {}) => ({
  id: PROPOSAL_ID,
  project_id: PROJECT_ID,
  drift_event_id: null,
  status: 'drafted',
  title: null,
  summary: null,
  diff_files: [],
  impacted_resources: [],
  gates: [],
  blast_radius: null,
  rollback_plan: null,
  change_windows: null,
  emergency_roles: [],
  created_by_agent: 'security-fix-agent',
  created_at: '2026-12-08T17:00:00Z',
  approved_by: null,
  approved_at: null,
  window_ok: null,
  draft_error: null,
  ...overrides,
});

// ---------------------------------------------------------------------------
// Fake transport (router keyed on method + url; bodies recorded for assertions)
// ---------------------------------------------------------------------------

interface CallRecord {
  url: string;
  method: string;
  body?: any;
}

interface ScenarioOptions {
  /** What GET /api/remediation/proposals/<id> answers. */
  proposalRow?: () => Record<string, unknown>;
}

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

const route = (url: string, method: string, opts: ScenarioOptions): Promise<Response> => {
  // Remediation proposals (P2c).
  if (method === 'POST' && url.includes('/api/remediation/proposals/security-fixes')) {
    return jsonResponse(201, { item: draftedProposal() });
  }
  if (method === 'GET' && url.includes(`/api/remediation/proposals/${PROPOSAL_ID}`)) {
    return jsonResponse(200, opts.proposalRow ? opts.proposalRow() : draftedProposal());
  }

  // Explicit accept-time save flush.
  if (method === 'POST' && url.includes('/api/code/save')) {
    return jsonResponse(200, {});
  }

  const marker = url.indexOf('/api/tofu/');
  if (marker >= 0) {
    const path = url.slice(marker);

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
    if (stage) return jsonResponse(200, STAGE_RESULT[stage]);
  }

  // Anything unrelated (repositories, model configs…) is benign plumbing.
  return jsonResponse(200, {});
};

const installFetch = (opts: ScenarioOptions = {}): CallRecord[] => {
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
    return route(url, method, opts);
  });
  vi.stubGlobal('fetch', impl);
  return calls;
};

const callsTo = (calls: CallRecord[], needle: string, method?: string) =>
  calls.filter((call) => call.url.includes(needle) && (!method || call.method === method));

// ---------------------------------------------------------------------------
// Rendering + stage-rail helpers (mirrored from tofuFlow.test.tsx)
// ---------------------------------------------------------------------------

const onAddLog = vi.fn();

const renderPanel = () =>
  render(
    <MonacoWorkspacePanel
      workspaceId={SID}
      projectId={PROJECT_ID}
      files={[MAIN_TF]}
      selectedFile={MAIN_TF}
      onFileSelect={vi.fn()}
      onAddLog={onAddLog}
    />
  );

const chipNode = (label: string): HTMLElement | null => {
  for (const element of screen.queryAllByText(label)) {
    const parent = element.parentElement;
    if (parent && parent.classList.contains('cursor-pointer')) return parent;
  }
  return null;
};

const chipShowsColour = (label: string, fragment: string): boolean => {
  const node = chipNode(label);
  return node ? node.querySelector(`[class*="${fragment}"]`) !== null : false;
};

const chipIsBlocked = (label: string): boolean =>
  chipNode(label)?.classList.contains('cursor-not-allowed') ?? true;

const runStageChip = async (label: string) => {
  const node = chipNode(label);
  if (!node) throw new Error(`stage chip "${label}" is not rendered`);
  fireEvent.click(node);
  await waitFor(() => expect(chipShowsColour(label, 'emerald')).toBe(true), { timeout: 4000 });
};

const runChainUpToSecurity = async () => {
  for (const stop of ['Format', 'Init', 'Validate']) {
    await runStageChip(stop);
  }
  // Security FAILS on purpose — wait for its findings to land in the pane.
  const node = chipNode('Security');
  if (!node) throw new Error('stage chip "Security" is not rendered');
  fireEvent.click(node);
  // T3: the Problems pane lives in the bottom dock. Wait for the finding to
  // land (present even while the pane is hidden), then activate the Problems
  // tab so the row is accessible before driving it.
  await screen.findByText('S3 bucket is publicly read');
  fireEvent.click(screen.getByTestId('dock-pane-tab-problems'));
  await screen.findByRole('button', { name: `Fix security problem with AI: S3 bucket is publicly read` });
};

const logMessages = (): string[] =>
  onAddLog.mock.calls.map((call) => String(call[0]?.message ?? ''));

// ---------------------------------------------------------------------------
// Suite
// ---------------------------------------------------------------------------

describe('MonacoWorkspacePanel — security Fix-with-AI flow', () => {
  let originalScrollTo: typeof window.scrollTo;

  beforeEach(() => {
    localStorage.setItem('iacgenie_token', TOKEN);
    originalScrollTo = window.scrollTo;
    window.scrollTo = (() => undefined) as typeof window.scrollTo;
    onAddLog.mockClear();
    toastMock.success.mockClear();
    toastMock.error.mockClear();
    vi.stubGlobal('WebSocket', undefined);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.scrollTo = originalScrollTo;
    localStorage.clear();
  });

  it('scenario 1 — commission → poll → approve: saves the fix and re-runs security', async () => {
    const calls = installFetch({
      proposalRow: () =>
        draftedProposal({
          status: 'drafted',
          title: 'Close CKV_AWS_20',
          summary: 'Set the bucket ACL to private.',
          diff_files: [
            { path: 'main.tf', before: OLD_CONTENT, after: NEW_CONTENT, added: 1, removed: 1 },
          ],
        }),
    });
    renderPanel();

    await waitFor(() => expect(chipIsBlocked('Format')).toBe(false), { timeout: 4000 });
    await runChainUpToSecurity();

    // Commission: click the finding's Fix button.
    fireEvent.click(
      screen.getByRole('button', { name: 'Fix security problem with AI: S3 bucket is publicly read' })
    );

    const commissionCalls = await waitFor(() => {
      const found = callsTo(calls, '/api/remediation/proposals/security-fixes', 'POST');
      expect(found.length).toBeGreaterThanOrEqual(1);
      return found;
    });
    const sentBody = commissionCalls[0].body;
    expect(sentBody.project_id).toBe(PROJECT_ID);
    expect(sentBody.source_session_id).toBe(SID);
    expect(sentBody.findings[0].check_id).toBe('CKV_AWS_20');
    expect(sentBody.findings[0].scanner).toBe('checkov');
    expect(sentBody.findings[0].severity).toBe('HIGH');
    expect(sentBody.files[0].path).toBe('main.tf');
    expect(sentBody.files[0].content).toBe(OLD_CONTENT);

    // The decision modal appears with the proposal's diff.
    const dialog = await screen.findByRole('dialog', { name: 'Remediation proposal' });
    expect(within(dialog).getByRole('button', { name: 'Show diff for main.tf' })).toBeInTheDocument();
    expect(within(dialog).getByText(new RegExp(PROPOSAL_ID))).toBeInTheDocument();

    // Audit: the ready entry names the proposal.
    await waitFor(() =>
      expect(logMessages().some((message) => message.includes(PROPOSAL_ID) && message.includes('ready'))).toBe(true)
    );

    // Approve → explicit save flush + security re-run.
    fireEvent.click(within(dialog).getByRole('button', { name: /Approve/ }));

    await waitFor(() => {
      const saves = callsTo(calls, '/api/code/save', 'POST');
      expect(saves.length).toBeGreaterThanOrEqual(1);
      const save = saves[saves.length - 1];
      expect(save.body.filepath).toBe('main.tf');
      expect(save.body.content).toBe(NEW_CONTENT);
      expect(save.body.workspace_id).toBe(SID);
    });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(
      () => expect(callsTo(calls, `/api/tofu/${SID}/security`, 'POST').length).toBeGreaterThanOrEqual(2),
      { timeout: 4000 }
    );
    await waitFor(() =>
      expect(
        logMessages().some((message) => message.includes(PROPOSAL_ID) && message.includes('applied'))
      ).toBe(true)
    );
  });

  const openDecisionModal = async () => {
    fireEvent.click(
      screen.getByRole('button', { name: 'Fix security problem with AI: S3 bucket is publicly read' })
    );
    return screen.findByRole('dialog', { name: 'Remediation proposal' });
  };

  it('scenario 2a — close via X/Esc/backdrop: dismiss WITHOUT deciding, NO refusal audit, buffers untouched', async () => {
    const calls = installFetch({
      proposalRow: () =>
        draftedProposal({
          diff_files: [
            { path: 'main.tf', before: OLD_CONTENT, after: NEW_CONTENT, added: 1, removed: 1 },
          ],
        }),
    });
    renderPanel();

    await waitFor(() => expect(chipIsBlocked('Format')).toBe(false), { timeout: 4000 });
    await runChainUpToSecurity();

    // (i) Header X closes without deciding.
    let dialog = await openDecisionModal();
    fireEvent.click(within(dialog).getByRole('button', { name: /Close repair diff/i }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // (ii) Esc closes without deciding (re-commission to reopen).
    dialog = await openDecisionModal();
    fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // (iii) Backdrop click closes without deciding (re-commission to reopen).
    dialog = await openDecisionModal();
    fireEvent.click(dialog.parentElement!);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Dismiss audits NOTHING: no refusal word anywhere in the log.
    expect(logMessages().some((message) => message.includes('rejected'))).toBe(false);
    // Nothing mutated: zero saves, buffer untouched.
    expect(callsTo(calls, '/api/code/save', 'POST')).toHaveLength(0);
    expect(MAIN_TF.content).toBe(OLD_CONTENT);
  });

  it('scenario 2b — explicit Reject button: buffers untouched, refusal audited', async () => {
    installFetch({
      proposalRow: () =>
        draftedProposal({
          diff_files: [
            { path: 'main.tf', before: OLD_CONTENT, after: NEW_CONTENT, added: 1, removed: 1 },
          ],
        }),
    });
    renderPanel();

    await waitFor(() => expect(chipIsBlocked('Format')).toBe(false), { timeout: 4000 });
    await runChainUpToSecurity();

    await openDecisionModal();
    // The audited refusal lives ONLY on the explicit footer Reject button.
    fireEvent.click(screen.getByTestId('proposal-reject'));

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(MAIN_TF.content).toBe(OLD_CONTENT);
    await waitFor(() =>
      expect(
        logMessages().some((message) => message.includes(PROPOSAL_ID) && message.includes('rejected'))
      ).toBe(true)
    );
  });

  it('scenario 3 — suppression_violation refusal: alert surfaces, no diff modal', async () => {
    const calls = installFetch({
      proposalRow: () =>
        draftedProposal({
          draft_error: 'suppression_violation: model proposed ignoring CKV_AWS_20',
        }),
    });
    renderPanel();

    await waitFor(() => expect(chipIsBlocked('Format')).toBe(false), { timeout: 4000 });
    await runChainUpToSecurity();

    fireEvent.click(
      screen.getByRole('button', { name: 'Fix security problem with AI: S3 bucket is publicly read' })
    );

    // The FIRST poll already returns the refusal — no timer games needed.
    const refusal = await screen.findByText(/AI refused to draft/);
    expect(refusal.closest('[role="alert"]')).not.toBeNull();
    expect(refusal.textContent).toContain('suppress');
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() =>
      expect(
        logMessages().some((message) => message.includes('AI refused to draft'))
      ).toBe(true)
    );
  });
});
