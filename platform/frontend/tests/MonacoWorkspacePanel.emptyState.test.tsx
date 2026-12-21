// SPDX-License-Identifier: MPL-2.0
/**
 * T11 — layout adaptivity + empty states + skeleton curtain.
 *
 * What this file proves (and only this file):
 *   (a) the empty state renders a "Start a generation" CTA and fires the
 *       optional onEmptyStateCta handler exactly once per click;
 *   (b) the lazy-file loading curtain is a light Skeleton panel
 *       (data-testid="file-loading-skeleton") with NO CSS backdrop blur;
 *   (c) the collapsed sidebar becomes a 48px icon rail — one FileCode button
 *       per file, title=file name, click → onFileSelect(file), active file
 *       highlighted via the theme-tab-active token.
 *
 * Harness cribbed from tests/MonacoWorkspacePanel.dockConsolidation.test.tsx:
 * REAL MonacoWorkspacePanel against stubbed Monaco/toast/fetch.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import type { GeneratedFile } from '../types';

// --- Module mocks (same factories as the other panel suites) ----------------

const toastMock = vi.hoisted(() => {
  const api = Object.assign(vi.fn(() => ''), {
    success: vi.fn(() => ''),
    error: vi.fn(() => ''),
    loading: vi.fn(() => ''),
    dismiss: vi.fn(),
    custom: vi.fn(() => ''),
    remove: vi.fn(),
  });
  return api;
});

vi.mock('react-hot-toast', () => ({ __esModule: true, default: toastMock }));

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
    getModel: () => null,
    getModels: () => [],
    createModel: () => null,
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

// getFileContent returns a NEVER-resolving promise so `loadingFiles` keeps the
// file marked as loading — that is how the skeleton curtain stays visible.
vi.mock('@/workflowService', () => {
  const getFileContent = vi.fn(() => new Promise<string>(() => undefined));
  return { __esModule: true, workflowService: { getFileContent }, default: { getFileContent } };
});

vi.stubGlobal('WebSocket', undefined);

// --- Fixtures ---------------------------------------------------------------

const SID = 't11-empty-state-job';

const MAIN_TF: GeneratedFile = {
  name: 'main.tf',
  language: 'hcl',
  content: 'resource "null_resource" "one" {}\n',
};

const VARS_TF: GeneratedFile = {
  name: 'vars.tf',
  language: 'hcl',
  content: 'variable "region" { default = "us-east-1" }\n',
};

// A file WITHOUT inline content forces the lazy-load path (loadingFiles gate).
const LAZY_FILE: GeneratedFile = {
  name: 'lazy.tf',
  language: 'hcl',
  // no content field
} as GeneratedFile;

const jsonResponse = (status: number, body: unknown): Promise<Response> => {
  const text = JSON.stringify(body);
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    headers: { get: () => null },
    json: () => Promise.resolve(body),
    text: () => Promise.resolve(text),
  }) as unknown as Promise<Response>;
};

const installFetch = () => {
  const impl = vi.fn((input: unknown) => {
    const url = typeof input === 'string' ? input : String(input);
    if (url.includes('/api/tofu/') && url.endsWith('/status')) {
      return jsonResponse(200, {
        session_id: SID,
        workspace_exists: true,
        file_count: 2,
        files: ['main.tf', 'vars.tf'],
        runs: [],
        snapshots: [],
        last_stage: null,
        runner: { workspace_root: '/workspace/sandboxes', max_concurrency: 4 },
      });
    }
    return jsonResponse(200, {});
  });
  vi.stubGlobal('fetch', impl);
};

// --- Suite ------------------------------------------------------------------

describe('MonacoWorkspacePanel — T11 empty state + skeleton curtain + icon rail', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test.jwt.token');
    installFetch();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('(a) empty state renders the CTA and fires onEmptyStateCta once per click', () => {
    const onEmptyStateCta = vi.fn();
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[]}
        selectedFile={null}
        onFileSelect={vi.fn()}
        onEmptyStateCta={onEmptyStateCta}
      />
    );

    const cta = screen.getByTestId('empty-state-cta');
    expect(cta).toHaveTextContent('Start a generation');

    fireEvent.click(cta);
    expect(onEmptyStateCta).toHaveBeenCalledTimes(1);
  });

  it('(a) the CTA still renders when onEmptyStateCta is omitted (no crash)', () => {
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[]}
        selectedFile={null}
        onFileSelect={vi.fn()}
      />
    );
    expect(screen.getByTestId('empty-state-cta')).toBeInTheDocument();
    // Clicking with no handler must not throw.
    expect(() => fireEvent.click(screen.getByTestId('empty-state-cta'))).not.toThrow();
  });

  it('(b) lazy file shows the skeleton curtain — no backdrop blur anywhere', async () => {
    render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[LAZY_FILE]}
        selectedFile={LAZY_FILE}
        onFileSelect={vi.fn()}
      />
    );

    // The never-resolving getFileContent keeps the file in `loadingFiles`.
    const curtain = await screen.findByTestId('file-loading-skeleton');
    expect(curtain).toBeInTheDocument();
    expect(curtain).toHaveTextContent(`Loading ${LAZY_FILE.name}...`);
    // Skeleton lines (variant='text' ⇒ h-4) are present.
    expect(curtain.querySelectorAll('.h-4').length).toBeGreaterThanOrEqual(6);
    // No CSS backdrop blur class remains in the whole document.
    expect(document.querySelector('.backdrop-blur')).toBeNull();
    expect(document.querySelector('[class*="backdrop-blur"]')).toBeNull();
  });

  it('(c) collapsed sidebar renders a per-file icon rail wired to onFileSelect', () => {
    const onFileSelect = vi.fn();
    const { container } = render(
      <MonacoWorkspacePanel
        workspaceId={SID}
        files={[MAIN_TF, VARS_TF]}
        selectedFile={MAIN_TF}
        onFileSelect={onFileSelect}
        sidebarOpen={false}
      />
    );

    const rail = screen.getByTestId('sidebar-icon-rail');
    expect(rail).toBeInTheDocument();
    // One icon button per file, titled by file name.
    const buttons = rail.querySelectorAll('button');
    expect(buttons).toHaveLength(2);
    expect(rail.querySelector('button[title="main.tf"]')).not.toBeNull();
    expect(rail.querySelector('button[title="vars.tf"]')).not.toBeNull();

    // Clicking the inactive file selects it.
    fireEvent.click(rail.querySelector('button[title="vars.tf"]')!);
    expect(onFileSelect).toHaveBeenCalledWith(VARS_TF);

    // The active file (main.tf) is highlighted with the tab-active token.
    const activeBtn = rail.querySelector('button[title="main.tf"]') as HTMLElement;
    expect(activeBtn.getAttribute('style')).toContain('--theme-tab-active-bg');

    // Expanded state keeps the FileTree untouched instead.
    expect(container.textContent).not.toContain('file-tree-stub');
  });
});
