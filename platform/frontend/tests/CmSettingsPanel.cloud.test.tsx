// SPDX-License-Identifier: MPL-2.0
/**
 * T4 (t_08b102d0) — Settings ▸ CM panel Cloud provider row.
 *
 * Mirrors CmSettingsPanel.test.tsx conventions (hoisted service doubles, direct
 * store seeding). Pins:
 *   1. the three cloud cards render (AWS / GCP / Azure),
 *   2. selecting one and saving calls `projectService.updateProject` with
 *      `cloud_provider` in the SAME project verb as cm_tool,
 *   3. a rejected write (422 vocabulary refusal) surfaces the server message
 *      and REVERTS the card selection.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import CmSettingsPanel from '../settings/CmSettingsPanel';
import { useAppStore } from '../store/useAppStore';
import toast from 'react-hot-toast';

const PROJECT_ID = 'proj-cloud-1';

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

function seedStores(opts: { cloudProvider?: string; cmTool?: string } = {}) {
  useAppStore.setState({
    currentProject: {
      id: PROJECT_ID,
      name: 'Atlas',
      cloud_provider: opts.cloudProvider ?? 'aws',
      cm_tool: opts.cmTool ?? 'none',
    } as never,
    hasProjectEditAccess: () => true,
    user: { uid: 'uid-1', roles: { projects: { [PROJECT_ID]: 'owner' } } },
  } as never);
}

describe('CmSettingsPanel — cloud provider row (T4)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    seedStores();
    cm.listBindings.mockResolvedValue([]);
    cm.listRuns.mockResolvedValue([]);
    cm.giteaStatus.mockResolvedValue({ configured: true, url: 'https://gitea.internal' });
    projects.updateProject.mockResolvedValue({ id: PROJECT_ID });
  });

  it('renders the three cloud provider cards', async () => {
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-panel')).toBeInTheDocument());
    for (const provider of ['aws', 'gcp', 'azure']) {
      expect(screen.getByTestId(`settings-cm-cloud-${provider}`)).toBeInTheDocument();
    }
    // AWS is the persisted default and starts selected.
    expect(screen.getByTestId('settings-cm-cloud-aws')).toHaveAttribute('aria-pressed', 'true');
  });

  it('persists the chosen provider through the existing project verb', async () => {
    projects.updateProject.mockResolvedValue({ id: PROJECT_ID, cloud_provider: 'gcp' });
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-panel')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-cm-cloud-gcp'));
    expect(screen.getByTestId('settings-cm-cloud-gcp')).toHaveAttribute('aria-pressed', 'true');

    fireEvent.click(screen.getByTestId('settings-cm-save-tool'));
    await waitFor(() => expect(projects.updateProject).toHaveBeenCalledTimes(1));
    const [id, patch] = projects.updateProject.mock.calls[0];
    expect(id).toBe(PROJECT_ID);
    // ONE payload carries BOTH elections — no parallel endpoint invented.
    expect(patch).toMatchObject({ cloud_provider: 'gcp', cm_tool: 'none' });
  });

  it('reverts the selection and shows the server message when the write fails', async () => {
    projects.updateProject.mockRejectedValue(new Error("Unsupported cloud_provider 'azure'"));
    render(<CmSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-cm-panel')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-cm-cloud-azure'));
    expect(screen.getByTestId('settings-cm-cloud-azure')).toHaveAttribute('aria-pressed', 'true');

    fireEvent.click(screen.getByTestId('settings-cm-save-tool'));
    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    // House honesty doctrine: the surfaced message is the server's.
    expect(vi.mocked(toast.error).mock.calls.some((c) => String(c[0]).includes('Unsupported cloud_provider'))).toBe(true);
    // The card selection snaps back to the persisted baseline.
    await waitFor(() =>
      expect(screen.getByTestId('settings-cm-cloud-aws')).toHaveAttribute('aria-pressed', 'true'),
    );
    expect(screen.getByTestId('settings-cm-cloud-azure')).toHaveAttribute('aria-pressed', 'false');
  });
});
