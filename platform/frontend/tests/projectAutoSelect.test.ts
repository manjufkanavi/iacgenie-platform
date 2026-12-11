// SPDX-License-Identifier: MPL-2.0
/**
 * P1.1 — auto-select a project after login (never show "No Project Selected"
 * to users who HAVE projects).
 *
 * Store-level spec for the `listProjects` rewrite in store/useAppStore.ts:
 * follows tests/OrgSwitcher.test.tsx idioms — mock the service module, capture
 * the REAL action before beforeEach swaps spies, reset BOTH stores via setState
 * between tests (module singletons are shared across the file), and drive the
 * real store action directly (no render).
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

const OLDER = { id: 'proj-old', name: 'older-project', description: '', updated_at: '2024-01-01T00:00:00Z' };
const NEWER = { id: 'proj-new', name: 'newer-project', description: '', updated_at: '2025-01-01T00:00:00Z' };

// Captured BEFORE any test swaps in spies (OrgSwitcher.test.tsx pattern): the
// auto-select specs below drive the REAL listProjects action.
const REAL_LIST_PROJECTS = useAppStore.getState().listProjects;

const listSpy = projectService.listProjects as ReturnType<typeof vi.fn>;
const getProjectSpy = projectService.getProject as ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  // Reset BOTH stores — module singletons persist across tests in this file.
  useAppStore.setState({
    projects: [],
    currentProject: null,
    isLoadingProjects: false,
    projectError: null,
    listProjects: REAL_LIST_PROJECTS,
  });
  useProjectStore.setState({
    currentProjectId: null,
    currentProject: null,
    isLoading: false,
    error: null,
  });
  // setCurrentProjectId -> fetchProject resolves through getProject; give it a row.
  getProjectSpy.mockImplementation(async (id: string) => ({
    id,
    name: `fetched-${id}`,
    description: '',
  }));
});

describe('P1.1 listProjects auto-selection (success path)', () => {
  it('(a) keeps a valid cached id even when it is NOT the most-recent project', async () => {
    localStorage.setItem('currentProjectId', 'proj-old');
    // API order deliberately puts NEWER first after sorting.
    listSpy.mockResolvedValue([NEWER, OLDER]);

    await useAppStore.getState().listProjects();

    expect(useAppStore.getState().currentProject?.id).toBe('proj-old');
    expect(localStorage.getItem('currentProjectId')).toBe('proj-old');
    expect(useProjectStore.getState().currentProjectId).toBe('proj-old');
    // Sorting still happened (P0.5 contract untouched)...
    expect(useAppStore.getState().projects.map((p) => p.id)).toEqual(['proj-new', 'proj-old']);
  });

  it('(b) selects the most-recently-updated project when nothing is cached', async () => {
    // Unsorted API rows: older first on purpose — sorting must reorder.
    listSpy.mockResolvedValue([OLDER, NEWER]);

    await useAppStore.getState().listProjects();

    // Asserted in ALL THREE persistence slots:
    expect(useAppStore.getState().currentProject?.id).toBe('proj-new');
    expect(localStorage.getItem('currentProjectId')).toBe('proj-new');
    expect(useProjectStore.getState().currentProjectId).toBe('proj-new');
    // ...and sorting respected despite API order.
    expect(useAppStore.getState().projects[0].id).toBe('proj-new');
  });

  it('(c) replaces a stale cached id with the first sorted project', async () => {
    localStorage.setItem('currentProjectId', 'ghost');
    listSpy.mockResolvedValue([NEWER]);

    await useAppStore.getState().listProjects();

    expect(useAppStore.getState().currentProject?.id).toBe('proj-new');
    expect(localStorage.getItem('currentProjectId')).toBe('proj-new');
    expect(useProjectStore.getState().currentProjectId).toBe('proj-new');
  });

  it('(d) selects nothing and writes NO localStorage when there are zero projects', async () => {
    listSpy.mockResolvedValue([]);

    await useAppStore.getState().listProjects();

    expect(useAppStore.getState().currentProject).toBeNull();
    expect(useProjectStore.getState().currentProjectId).toBeNull();
    expect(localStorage.getItem('currentProjectId')).toBeNull();
  });

  it('(f) is idempotent: a second run with a valid cached id is a no-op', async () => {
    localStorage.setItem('currentProjectId', 'proj-old');
    listSpy.mockResolvedValue([NEWER, OLDER]);

    await useAppStore.getState().listProjects();
    const callsAfterFirstRun = getProjectSpy.mock.calls.length;
    expect(callsAfterFirstRun).toBeGreaterThan(0);

    await useAppStore.getState().listProjects();
    expect(getProjectSpy.mock.calls.length).toBe(callsAfterFirstRun);
    expect(useAppStore.getState().currentProject?.id).toBe('proj-old');
    expect(localStorage.getItem('currentProjectId')).toBe('proj-old');
  });
});

describe('P1.1 listProjects offline floor (catch path)', () => {
  it('(e) auto-selects from the SORTED cache and records projectError', async () => {
    localStorage.setItem('projects', JSON.stringify([OLDER, NEWER]));
    listSpy.mockRejectedValue(new Error('network down'));

    await useAppStore.getState().listProjects();

    expect(useAppStore.getState().projectError).toBe('network down');
    expect(useAppStore.getState().projects[0].id).toBe('proj-new');
    expect(useAppStore.getState().currentProject?.id).toBe('proj-new');
    expect(localStorage.getItem('currentProjectId')).toBe('proj-new');
    expect(useProjectStore.getState().currentProjectId).toBe('proj-new');
  });
});
