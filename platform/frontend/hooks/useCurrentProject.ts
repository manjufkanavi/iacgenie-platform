// SPDX-License-Identifier: MPL-2.0
/**
 * useCurrentProject — P1.1: one reader for "which project am I in?",
 * papering over the two-store drift instead of merging the stores.
 * Precedence: useProjectStore.currentProjectId (what the top-bar picker and
 * auto-selection write) first, useAppStore.currentProject?.id second.
 * An empty-string id (DangerZone forget-flow writes '') counts as unselected.
 */
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';

export interface CurrentProjectRef { id: string; name: string; }

export interface UseCurrentProjectResult {
    projectId: string | null;
    /** Best-known object for the resolved id; name may be '' when only an id is known. */
    project: CurrentProjectRef | null;
}

export function useCurrentProject(): UseCurrentProjectResult {
    const projectStoreId = useProjectStore((s) => s.currentProjectId);
    const projectStoreMeta = useProjectStore((s) => s.currentProject);
    const appProject = useAppStore((s) => s.currentProject);

    const projectId = (projectStoreId || appProject?.id || null) || null; // '' -> null
    const project =
        (appProject && appProject.id === projectId ? { id: appProject.id, name: appProject.name } : null) ??
        (projectStoreMeta && projectStoreMeta.id === projectId
            ? { id: projectStoreMeta.id, name: projectStoreMeta.name } : null) ??
        (projectId ? { id: projectId, name: '' } : null);

    return { projectId, project };
}

export default useCurrentProject;
