// SPDX-License-Identifier: MPL-2.0
/**
 * Kanban t_ee25c366 — SandboxPanel wiring into Settings page.
 *
 * Verifies that:
 *   1. The 'sandbox' tab appears in the settings navigation.
 *   2. SandboxPanel renders when cm_sim_enabled is true on the current project.
 *   3. A disabled message renders when cm_sim_enabled is false/absent.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import SettingsPage from '../pages/SettingsPage';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';

const PROJECT_ID = 'proj-sandbox-wire-1';

// --- Stub heavy transitive imports (same pattern as SettingsDeepLinks.test.tsx) ---
vi.mock('../ModelConfigPanel', () => ({ default: () => <div data-testid="stub-model-config-panel" /> }));
vi.mock('../EditableProjectInfo', () => ({ default: () => <div data-testid="stub-editable-project-info" /> }));
vi.mock('../SettingsPanel', () => ({ default: () => <div data-testid="stub-settings-panel" /> }));
vi.mock('../settings/RepoConfigPanel', () => ({ default: () => <div /> }));
vi.mock('../settings/CloudCredentialsSettings', () => ({ default: () => <div /> }));
vi.mock('../forms/TeamMemberForm', () => ({ default: () => <div /> }));
vi.mock('../forms/IntegrationForm', () => ({ default: () => <div /> }));
vi.mock('../list-items/TeamMemberItem', () => ({ default: () => <div /> }));
vi.mock('../list-items/IntegrationItem', () => ({ default: () => <div /> }));
vi.mock('../settings/CmSettingsPanel', () => ({ default: () => <div data-testid="stub-cm-panel" /> }));
vi.mock('../settings/StateSettingsPanel', () => ({ default: () => <div /> }));
vi.mock('../settings/IdpGroupMappingPanel', () => ({ default: () => <div /> }));
vi.mock('../settings/DangerZonePanel', () => ({ default: () => <div /> }));
vi.mock('../pages/DeveloperSettingsPage', () => ({ default: () => <div /> }));
vi.mock('../pages/AuditLogPage', () => ({ default: () => <div /> }));
vi.mock('../pages/LicensePage', () => ({ default: () => <div /> }));

// --- Hoisted mocks (same pattern as SandboxPanel.test.tsx) ---
const sandbox = vi.hoisted(() => ({
  deploy: vi.fn(),
  status: vi.fn(),
  teardown: vi.fn(),
  logs: vi.fn(),
}));

vi.mock('../services/cmSandboxService', () => {
  class CmSandboxError extends Error {
    readonly status: number;
    readonly code: string;
    constructor(message: string, status: number, code: string) {
      super(message);
      this.name = 'CmSandboxError';
      this.status = status;
      this.code = code;
    }
  }
  return {
    __esModule: true,
    CmSandboxError,
    cmSandboxService: {
      deploy: (...args: unknown[]) => sandbox.deploy(...args),
      status: (...args: unknown[]) => sandbox.status(...args),
      teardown: (...args: unknown[]) => sandbox.teardown(...args),
      logs: (...args: unknown[]) => sandbox.logs(...args),
    },
    default: {
      deploy: (...args: unknown[]) => sandbox.deploy(...args),
      status: (...args: unknown[]) => sandbox.status(...args),
      teardown: (...args: unknown[]) => sandbox.teardown(...args),
      logs: (...args: unknown[]) => sandbox.logs(...args),
    },
  };
});

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

// CM service mocks (needed because CmSettingsPanel is imported by SettingsPage)
const cm = vi.hoisted(() => ({
  listBindings: vi.fn(),
  createBinding: vi.fn(),
  updateBinding: vi.fn(),
  listRuns: vi.fn(),
  giteaStatus: vi.fn(),
  repoCheck: vi.fn(),
  previewSpecs: vi.fn(),
}));

vi.mock('../services/cmService', () => ({
  __esModule: true,
  cmService: {
    listBindings: (...args: unknown[]) => cm.listBindings(...args),
    createBinding: (...args: unknown[]) => cm.createBinding(...args),
    updateBinding: (...args: unknown[]) => cm.updateBinding(...args),
    listRuns: (...args: unknown[]) => cm.listRuns(...args),
    giteaStatus: (...args: unknown[]) => cm.giteaStatus(...args),
    repoCheck: (...args: unknown[]) => cm.repoCheck(...args),
    previewSpecs: (...args: unknown[]) => cm.previewSpecs(...args),
  },
  default: {
    listBindings: (...args: unknown[]) => cm.listBindings(...args),
  },
}));

const projects = vi.hoisted(() => ({ updateProject: vi.fn() }));
vi.mock('../services/projectService', () => ({
  __esModule: true,
  projectService: { updateProject: (...args: unknown[]) => projects.updateProject(...args) },
}));

// --- Store seeding (same pattern as SettingsDeepLinks.test.tsx) ---
function seedStores(opts: { cmSimEnabled?: boolean; cmTool?: string } = {}) {
  useAppStore.setState({
    currentProject: {
      id: PROJECT_ID,
      name: 'Atlas',
      cm_tool: opts.cmTool ?? 'ansible',
      cm_sim_enabled: opts.cmSimEnabled ?? false,
    } as never,
    hasProjectEditAccess: () => true,
    user: { uid: 'uid-1', roles: { projects: { [PROJECT_ID]: 'owner' } } },
  } as never);
  useProjectStore.setState({ currentProjectId: PROJECT_ID });
}

function renderAtSandboxTab() {
  return render(
    <MemoryRouter initialEntries={['/settings/sandbox']}>
      <Routes>
        <Route path="/settings/:tab" element={<SettingsPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('SandboxPanel wiring (t_ee25c366)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // Default: empty sandbox status so SandboxPanel doesn't crash on mount.
    sandbox.status.mockResolvedValue({
      policy: { enabled: true, profile: 'container-native', cm_tool: 'ansible', node_count: 1, image: null },
      containers: [],
      last_run: null,
      sim: true,
      watermark: 'SIMULATED',
    });
    sandbox.logs.mockResolvedValue({
      run_id: 'r-1',
      status: 'succeeded',
      exit_code: 0,
      log_tail: '',
      sim: true,
      watermark: 'SIMULATED',
    });
    // CM service defaults (CmSettingsPanel is stubbed but other imports may probe).
    cm.listBindings.mockResolvedValue([]);
    cm.listRuns.mockResolvedValue([]);
    cm.giteaStatus.mockResolvedValue({ configured: false });
    projects.updateProject.mockResolvedValue({ id: PROJECT_ID });
    // Global fetch stub (SettingsDeepLinks pattern).
    globalThis.fetch = vi.fn(() =>
      Promise.resolve(new Response(JSON.stringify({}), { status: 200, headers: { 'content-type': 'application/json' } })),
    ) as never;
  });

  it('renders a "sandbox" tab in the settings navigation', async () => {
    seedStores({ cmSimEnabled: true });
    renderAtSandboxTab();

    await waitFor(() => expect(screen.getByTestId('settings-page')).toBeInTheDocument());
    // The nav item should exist in both desktop sidebar and mobile strip.
    const navItems = screen.getAllByTestId('settings-nav-sandbox');
    expect(navItems.length).toBeGreaterThanOrEqual(1);
  });

  it('renders SandboxPanel when cm_sim_enabled is true', async () => {
    seedStores({ cmSimEnabled: true, cmTool: 'ansible' });
    renderAtSandboxTab();

    await waitFor(() => expect(screen.getByTestId('sandbox-panel')).toBeInTheDocument());
    // The SIMULATED badge must be visible (honesty contract).
    expect(screen.getByTestId('sandbox-simulated-badge')).toBeInTheDocument();
  });

  it('shows a disabled message when cm_sim_enabled is false', async () => {
    seedStores({ cmSimEnabled: false });
    renderAtSandboxTab();

    await waitFor(() => expect(screen.getByTestId('settings-sandbox-disabled')).toBeInTheDocument());
    // SandboxPanel itself should NOT be rendered.
    expect(screen.queryByTestId('sandbox-panel')).not.toBeInTheDocument();
  });

  it('shows a disabled message when cm_sim_enabled is absent (pre-feature project)', async () => {
    // Seed without cm_sim_enabled at all — simulates a project predating the feature.
    useAppStore.setState({
      currentProject: {
        id: PROJECT_ID,
        name: 'Legacy',
        cm_tool: 'ansible',
        // No cm_sim_enabled field
      } as never,
      hasProjectEditAccess: () => true,
      user: { uid: 'uid-1', roles: { projects: { [PROJECT_ID]: 'owner' } } },
    } as never);
    renderAtSandboxTab();

    await waitFor(() => expect(screen.getByTestId('settings-sandbox-disabled')).toBeInTheDocument());
    expect(screen.queryByTestId('sandbox-panel')).not.toBeInTheDocument();
  });
});