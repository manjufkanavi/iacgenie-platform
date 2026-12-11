// SPDX-License-Identifier: MPL-2.0
/**
 * P1.1 — hooks/useCurrentProject: one reader over the two-store drift.
 * Uses renderHook (as tests/useAbilities.test.tsx does) and drives the stores
 * via setState wrapped in act() so the hook re-renders cleanly.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';

import useCurrentProject from '../hooks/useCurrentProject';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';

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

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  useAppStore.setState({ currentProject: null });
  useProjectStore.setState({ currentProjectId: null, currentProject: null });
});

describe('useCurrentProject', () => {
  it('(g) prefers the project-store id; falls back to the app-store object', () => {
    // Project-store id set, app store empty -> project-store wins.
    act(() => {
      useProjectStore.setState({ currentProjectId: 'proj-store' });
    });
    const first = renderHook(() => useCurrentProject());
    expect(first.result.current.projectId).toBe('proj-store');
    first.unmount();

    // App-store-only -> app id returned.
    act(() => {
      useProjectStore.setState({ currentProjectId: null });
      useAppStore.setState({
        currentProject: { id: 'proj-app', name: 'App Project', description: '' },
      });
    });
    const second = renderHook(() => useCurrentProject());
    expect(second.result.current.projectId).toBe('proj-app');
  });

  it('(h) both empty -> { projectId: null, project: null }; \'\' counts as unselected', () => {
    const { result } = renderHook(() => useCurrentProject());
    expect(result.current).toEqual({ projectId: null, project: null });

    // DangerZone forget-flow writes '' — treated as unselected.
    act(() => {
      useProjectStore.setState({ currentProjectId: '' });
    });
    expect(result.current).toEqual({ projectId: null, project: null });
  });

  it('(i) resolves project.name: app object -> project-store meta -> \'\'', () => {
    // Only an id known -> name ''.
    act(() => {
      useProjectStore.setState({ currentProjectId: 'proj-1' });
    });
    let view = renderHook(() => useCurrentProject());
    expect(view.result.current.project).toEqual({ id: 'proj-1', name: '' });
    view.unmount();

    // Project-store meta matching the id -> its name.
    act(() => {
      useProjectStore.setState({
        currentProjectId: 'proj-1',
        currentProject: { id: 'proj-1', name: 'Meta Name', description: '' },
      });
    });
    view = renderHook(() => useCurrentProject());
    expect(view.result.current.project).toEqual({ id: 'proj-1', name: 'Meta Name' });
    view.unmount();

    // App-store object matching the id wins over meta.
    act(() => {
      useAppStore.setState({
        currentProject: { id: 'proj-1', name: 'App Name', description: '' },
      });
    });
    view = renderHook(() => useCurrentProject());
    expect(view.result.current.project).toEqual({ id: 'proj-1', name: 'App Name' });
  });
});
