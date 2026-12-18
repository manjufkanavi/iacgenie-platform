// SPDX-License-Identifier: MPL-2.0
/**
 * F1.5 — Settings ▸ Configuration Management panel.
 *
 * Setup mirrors `PipelineDetailView.humanReviewGuard.test.tsx`: the services are
 * hoisted doubles (no fetch, no network), the stores are seeded directly, and the
 * assertions are about BEHAVIOUR a user can observe:
 *
 *   1. all four tool choices render,
 *   2. choosing Ansible and pressing Save calls `projectService.updateProject`
 *      with `{ cm_tool: 'ansible' }` — the EXISTING project verb, not a new one,
 *   3. "Test connection" renders the per-path probe table the backend returned,
 *   4. a read-only visitor sees the configuration but not the controls.
 *   5. saving a binding while tool=None is refused (the backend cannot express
 *      'none'), and an unsaved tool selection warns before being discarded.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import CmSettingsPanel from '../settings/CmSettingsPanel';
import { useAppStore } from '../store/useAppStore';

const PROJECT_ID = 'proj-cm-1';

const cm = vi.hoisted(() => ({
  listBindings: vi.fn(),
  createBinding: vi.fn(),
  updateBinding: vi.fn(),
  listRuns: vi.fn(),
  giteaStatus: vi.fn(),
  repoCheck: vi.fn(),
  previewSpecs: vi.fn(),
}));

const projects = vi.hoisted(() => ({ updateProject: vi.fn() }));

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

vi.mock('../services/projectService', () => ({
  __esModule: true,
  projectService: { updateProject: (...args: unknown[]) => projects.updateProject(...args) },
}));

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

const BINDING = {
  id: 'bind-1',
  project_id: PROJECT_ID,
  name: 'pipeline',
  cm_type: 'ansible',
  inventory: { hosts: ['web1'] },
  config: {},
  secret_ref: 'kv/iacgenie/prod',
  enabled: true,
  repo_url: 'https://gitea.internal/ops/web-stack.git',
  repo_branch: 'main',
  repo_subdir: 'ansible',
  inventory_mode: 'tofu_outputs',
  updated_at: '2026-12-10T00:00:00Z',
};

function seedStores(
  opts: { cmTool?: string; editable?: boolean; cmSettings?: Record<string, unknown> } = {},
) {
  useAppStore.setState({
    currentProject: {
      id: PROJECT_ID,
      name: 'Atlas',
      cm_tool: opts.cmTool ?? 'none',
      ...(opts.cmSettings ?? {}),
    } as never,
    hasProjectEditAccess: () => opts.editable ?? true,
    user: { uid: 'uid-1', roles: { projects: { [PROJECT_ID]: 'owner' } } },
  } as never);
}

describe('CmSettingsPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    seedStores({ cmTool: 'none' });
    cm.listBindings.mockResolvedValue([BINDING]);
    cm.listRuns.mockResolvedValue([]);
    cm.giteaStatus.mockResolvedValue({ configured: true, url: 'https://gitea.internal' });
    cm.repoCheck.mockResolvedValue({
      ok: true,
      probed: [
        { path: 'ansible/site.yml', found: true },
        { path: 'ansible/playbook.yml', found: false },
      ],
    });
    projects.updateProject.mockResolvedValue({ id: PROJECT_ID });
  });

  it('renders all four tool choices', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);

    await waitFor(() => expect(screen.getByTestId('settings-cm-panel')).toBeInTheDocument());
    for (const tool of ['none', 'ansible', 'chef', 'puppet']) {
      expect(screen.getByTestId(`settings-cm-tool-${tool}`)).toBeInTheDocument();
    }
    // Plain-language comparison, not jargon soup.
    expect(screen.getByText(/YAML playbooks pushed over SSH/i)).toBeInTheDocument();
  });

  it('explains the default/fallback semantics of the elected tool (P5.1)', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);

    await waitFor(() => expect(screen.getByTestId('settings-cm-default-copy')).toBeInTheDocument());
    expect(screen.getByTestId('settings-cm-default-copy')).toHaveTextContent(/project default/i);
    expect(screen.getByTestId('settings-cm-default-pill')).toHaveTextContent(/default \(fallback\)/i);
  });

  it('persists the chosen tool through the existing project verb', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-tool-ansible')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-cm-tool-ansible'));
    fireEvent.click(screen.getByTestId('settings-cm-save-tool'));

    await waitFor(() =>
      expect(projects.updateProject).toHaveBeenCalledWith(
        PROJECT_ID,
        expect.objectContaining({ cm_tool: 'ansible' }),
      ),
    );
  });

  it('loads the binding and reports the Gitea pill', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);

    await waitFor(() => expect(cm.listBindings).toHaveBeenCalledWith(PROJECT_ID));
    expect(screen.getByTestId('settings-cm-gitea-pill')).toHaveTextContent('Gitea connected');
    expect(screen.getByTestId('settings-cm-repo-url')).toHaveValue(BINDING.repo_url);
    expect(screen.getByTestId('settings-cm-secret-ref')).toHaveValue('kv/iacgenie/prod');
  });

  it('renders the probe table returned by the repo check', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-repo-test')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-cm-repo-test'));

    await waitFor(() => expect(cm.repoCheck).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByTestId('settings-cm-repo-summary')).toHaveTextContent(/found/i));
    const entries = screen.getAllByTestId('settings-cm-probe-entry');
    expect(entries).toHaveLength(2);
    expect(entries[0]).toHaveTextContent('ansible/site.yml');
  });

  it('switches to a manual host list when that mode is picked', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-inventory-mode-manual')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-cm-inventory-mode-manual'));

    const hosts = screen.getByTestId('settings-cm-hosts');
    expect(hosts).toBeInTheDocument();
    expect(hosts).toHaveValue('web1');
  });

  it('shows read-only visitors the configuration without the controls', async () => {
    seedStores({ cmTool: 'ansible', editable: false });
    render(<CmSettingsPanel projectId={PROJECT_ID} />);

    await waitFor(() => expect(screen.getByTestId('settings-cm-readonly')).toBeInTheDocument());
    expect(screen.getByTestId('settings-cm-save-tool')).toBeDisabled();
    expect(screen.getByTestId('settings-cm-save-binding')).toBeDisabled();
    expect(screen.getByTestId('settings-cm-tool-ansible')).toBeDisabled();
  });

  it('states the empty-history truth instead of inventing runs', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);

    await waitFor(() =>
      expect(screen.getByTestId('settings-cm-runs-empty')).toHaveTextContent(/No runs yet/i),
    );
  });

  it('blocks binding a repository while no configuration manager is chosen', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-save-binding')).toBeInTheDocument());

    // Seeded cm_tool is 'none': the save action is disabled and says why.
    expect(screen.getByTestId('settings-cm-save-binding')).toBeDisabled();
    expect(screen.getByTestId('settings-cm-binding-needs-tool')).toHaveTextContent(
      /choose a configuration manager before binding a repository/i,
    );
    expect(cm.createBinding).not.toHaveBeenCalled();
    expect(cm.updateBinding).not.toHaveBeenCalled();
  });

  it('writes the chosen tool into the binding, never a coerced one', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-save-binding')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-cm-tool-chef'));
    expect(screen.getByTestId('settings-cm-save-binding')).toBeEnabled();
    fireEvent.click(screen.getByTestId('settings-cm-save-binding'));

    await waitFor(() =>
      expect(cm.updateBinding).toHaveBeenCalledWith(
        PROJECT_ID,
        'bind-1',
        expect.objectContaining({ cm_type: 'chef' }),
      ),
    );
  });

  it('warns before discarding an unsaved tool selection when switching cards', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-tool-ansible')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-cm-tool-ansible'));
    expect(screen.getByTestId('settings-cm-tool-dirty')).toHaveTextContent(/Ansible/);

    // Switching to another card asks first instead of silently dropping Ansible.
    fireEvent.click(screen.getByTestId('settings-cm-tool-chef'));
    expect(screen.getByTestId('settings-cm-tool-switch')).toHaveTextContent(/unsaved/i);

    // Cancel keeps the unsaved Ansible selection.
    fireEvent.click(screen.getByTestId('settings-cm-tool-switch-cancel'));
    expect(screen.queryByTestId('settings-cm-tool-switch')).not.toBeInTheDocument();
    expect(screen.getByTestId('settings-cm-tool-ansible')).toHaveAttribute('aria-pressed', 'true');

    // Confirm switches, and the banner follows the new unsaved selection.
    fireEvent.click(screen.getByTestId('settings-cm-tool-chef'));
    fireEvent.click(screen.getByTestId('settings-cm-tool-switch-confirm'));
    expect(screen.getByTestId('settings-cm-tool-chef')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('settings-cm-tool-dirty')).toHaveTextContent(/Chef/);
  });

  it('discards an unsaved tool selection back to the persisted one', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-tool-ansible')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-cm-tool-ansible'));
    expect(screen.getByTestId('settings-cm-tool-dirty')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('settings-cm-tool-discard'));
    expect(screen.queryByTestId('settings-cm-tool-dirty')).not.toBeInTheDocument();
    expect(screen.getByTestId('settings-cm-tool-none')).toHaveAttribute('aria-pressed', 'true');
  });

  it('clears the unsaved banner once the tool save succeeds', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-tool-ansible')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-cm-tool-ansible'));
    expect(screen.getByTestId('settings-cm-tool-dirty')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('settings-cm-save-tool'));

    await waitFor(() =>
      expect(projects.updateProject).toHaveBeenCalledWith(
        PROJECT_ID,
        expect.objectContaining({ cm_tool: 'ansible' }),
      ),
    );
    await waitFor(() =>
      expect(screen.queryByTestId('settings-cm-tool-dirty')).not.toBeInTheDocument(),
    );
  });

  // --- t_d43eed61: sandbox mode + drift detection --------------------------

  it('reveals the sandbox profile dropdown only when the sandbox toggle is on', async () => {
    seedStores({ cmTool: 'ansible' });
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-sandbox-toggle')).toBeInTheDocument());

    // Profile picker hidden while running against real infrastructure.
    expect(screen.queryByTestId('settings-cm-sandbox-profile')).not.toBeInTheDocument();
    expect(screen.queryByTestId('settings-cm-sim-badge')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('settings-cm-sandbox-toggle'));

    const profile = screen.getByTestId('settings-cm-sandbox-profile');
    expect(profile).toBeInTheDocument();
    expect(profile).toHaveValue('container-native');
    expect(screen.getByTestId('settings-cm-sim-badge')).toHaveTextContent(/simulated/i);

    fireEvent.change(profile, { target: { value: 'tfstate-mirror' } });
    expect(screen.getByTestId('settings-cm-sim-profile-hint')).toHaveTextContent(/check\/noop/i);
  });

  it('reveals interval and channels only when drift scans are enabled', async () => {
    seedStores({ cmTool: 'ansible' });
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-drift-toggle')).toBeInTheDocument());

    expect(screen.queryByTestId('settings-cm-drift-interval')).not.toBeInTheDocument();
    expect(screen.queryByTestId('settings-cm-drift-channel-email')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('settings-cm-drift-toggle'));

    const interval = screen.getByTestId('settings-cm-drift-interval');
    expect(interval).toBeInTheDocument();
    expect(interval).toHaveValue('1440');
    fireEvent.change(interval, { target: { value: '60' } });
    expect(interval).toHaveValue('60');

    // Default channel (in-app) is checked; the others start unchecked.
    expect(screen.getByTestId('settings-cm-drift-channel-in-app')).toBeChecked();
    expect(screen.getByTestId('settings-cm-drift-channel-slack')).not.toBeChecked();
    fireEvent.click(screen.getByTestId('settings-cm-drift-channel-slack'));
    expect(screen.getByTestId('settings-cm-drift-channel-slack')).toBeChecked();
  });

  it('saves all five CM settings through the existing project verb', async () => {
    seedStores({ cmTool: 'ansible' });
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-save')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-cm-sandbox-toggle'));
    fireEvent.change(screen.getByTestId('settings-cm-sandbox-profile'), {
      target: { value: 'plan-only' },
    });
    fireEvent.click(screen.getByTestId('settings-cm-drift-toggle'));
    fireEvent.change(screen.getByTestId('settings-cm-drift-interval'), { target: { value: '360' } });
    fireEvent.click(screen.getByTestId('settings-cm-drift-channel-email'));
    fireEvent.click(screen.getByTestId('settings-cm-save'));

    await waitFor(() =>
      expect(projects.updateProject).toHaveBeenCalledWith(
        PROJECT_ID,
        expect.objectContaining({
          cm_tool: 'ansible',
          cm_sim_enabled: true,
          cm_sim_profile: 'plan-only',
          cm_drift_enabled: true,
          cm_drift_interval_minutes: 360,
          cm_drift_channels: ['in-app', 'email'],
        }),
      ),
    );
  });

  it('hides the sandbox/drift sections while no configuration manager is chosen', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-tools')).toBeInTheDocument());

    expect(screen.queryByTestId('settings-cm-sandbox-toggle')).not.toBeInTheDocument();
    expect(screen.queryByTestId('settings-cm-drift-toggle')).not.toBeInTheDocument();
  });
});
