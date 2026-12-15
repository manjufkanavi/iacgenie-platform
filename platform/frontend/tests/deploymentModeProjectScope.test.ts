// SPDX-License-Identifier: MPL-2.0
/**
 * ST-3 — deploymentMode is a per-PROJECT property: a loaded project's stored
 * value wins over the browser-local cache, and switching mode persists through
 * projectService.updateProject (revert-on-failure keeps the UI honest).
 * Store-level spec following tests/projectAutoSelect.test.ts idioms: mock the
 * service module, reset BOTH stores via setState, drive the real store actions.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { projectService } from '../services/projectService';

vi.mock('../services/projectService', () => ({
  projectService: {
    listProjects: vi.fn(),
    createProject: vi.fn(),
    updateProject: vi.fn(),
    getProject: vi.fn(),
    deleteProject: vi.fn(),
  },
  extractDetailMessage: undefined,
}));

vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}));

const listSpy = projectService.listProjects as ReturnType<typeof vi.fn>;
const getProjectSpy = projectService.getProject as ReturnType<typeof vi.fn>;
const updateProjectSpy = projectService.updateProject as ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  useAppStore.setState({
    projects: [],
    currentProject: null,
    isLoadingProjects: false,
    projectError: null,
    deploymentMode: 'aws',
  });
  useProjectStore.setState({
    currentProjectId: null,
    currentProject: null,
    isLoading: false,
    error: null,
  });
});

describe('ST-3 hydration: the project row wins over the browser cache', () => {
  it('(a) setCurrentProjectId adopts the stored deployment_mode and refreshes the cache', async () => {
    localStorage.setItem('iacgenie_deployment_mode', 'localstack'); // stale cache
    useAppStore.setState({ deploymentMode: 'localstack' });
    getProjectSpy.mockResolvedValue({
      id: 'p1', name: 'proj-one', description: '', deployment_mode: 'offline',
    });

    await useAppStore.getState().setCurrentProjectId('p1');

    expect(useAppStore.getState().deploymentMode).toBe('offline');
    expect(localStorage.getItem('iacgenie_deployment_mode')).toBe('offline');
    expect(useAppStore.getState().currentProject?.id).toBe('p1');
  });

  it('(b) listProjects auto-selection adopts the stored deployment_mode', async () => {
    localStorage.setItem('iacgenie_deployment_mode', 'localstack');
    useAppStore.setState({ deploymentMode: 'localstack' });
    listSpy.mockResolvedValue([
      { id: 'p1', name: 'proj-one', description: '', deployment_mode: 'aws' },
    ]);

    await useAppStore.getState().listProjects();

    expect(useAppStore.getState().deploymentMode).toBe('aws');
    expect(useAppStore.getState().currentProject?.id).toBe('p1');
  });

  it('(c) a row WITHOUT deployment_mode leaves the current value alone (pre-ST-3 cache)', async () => {
    useAppStore.setState({ deploymentMode: 'localstack' });
    getProjectSpy.mockResolvedValue({ id: 'p1', name: 'legacy', description: '' });

    await useAppStore.getState().setCurrentProjectId('p1');

    expect(useAppStore.getState().deploymentMode).toBe('localstack');
  });
});

describe('ST-3 persistence: switching mode writes the project row', () => {
  it('(d) with a project selected, updateProject persists and state merges the server row', async () => {
    useAppStore.setState({
      currentProject: { id: 'p1', name: 'proj-one', description: '', deployment_mode: 'aws' },
    });
    updateProjectSpy.mockResolvedValue({
      id: 'p1', name: 'proj-one', description: '', deployment_mode: 'localstack',
    });

    useAppStore.getState().setDeploymentMode('localstack');

    await vi.waitFor(() =>
      expect(updateProjectSpy).toHaveBeenCalledWith('p1', { deployment_mode: 'localstack' })
    );
    expect(useAppStore.getState().deploymentMode).toBe('localstack');
    expect(useAppStore.getState().currentProject?.deployment_mode).toBe('localstack');
    expect(localStorage.getItem('iacgenie_deployment_mode')).toBe('localstack');
  });

  it('(e) with NO project selected, behavior stays browser-local (today\'s semantics)', () => {
    useAppStore.setState({ currentProject: null });

    useAppStore.getState().setDeploymentMode('offline');

    expect(updateProjectSpy).not.toHaveBeenCalled();
    expect(useAppStore.getState().deploymentMode).toBe('offline');
    expect(localStorage.getItem('iacgenie_deployment_mode')).toBe('offline');
  });

  it('(f) a failed save reverts the optimistic value and restores the cache', async () => {
    useAppStore.setState({
      deploymentMode: 'aws',
      currentProject: { id: 'p1', name: 'proj-one', description: '', deployment_mode: 'aws' },
    });
    updateProjectSpy.mockRejectedValue(new Error('boom'));

    useAppStore.getState().setDeploymentMode('localstack');

    await vi.waitFor(() => expect(useAppStore.getState().deploymentMode).toBe('aws'));
    expect(localStorage.getItem('iacgenie_deployment_mode')).toBe('aws');
  });
});
