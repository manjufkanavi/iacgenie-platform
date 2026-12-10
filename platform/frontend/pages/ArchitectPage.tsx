// SPDX-License-Identifier: MPL-2.0
/**
 * `/architect` — thin page wrapper around {@link ArchitectStage} (EVOLUTION-PLAN F3.5).
 *
 * PROJECT RESOLUTION follows the same ladder the rest of the app uses:
 *   1. `useProjectStore.currentProjectId` (what the top-bar project picker sets),
 *   2. `useAppStore.currentProject` (hydrated from the session/storage),
 *   3. an explicit selector fed by `projectService.listProjects()` for anyone who
 *      lands here cold. Proposing designs against an UNKNOWN project would tag the
 *      session with a blank owner, so the stage stays inert until one is chosen.
 *
 * The page owns no proposal logic - that lives in the pipeline component so the
 * Generator can embed the same stage later.
 */
import React, { useEffect, useMemo, useState } from 'react';
import { Compass, FolderOpen } from 'lucide-react';
import ArchitectStage from '../pipeline/ArchitectStage';
import type { ArchitectSelectionPayload } from '../pipeline/ArchitectStage';
import { projectService } from '../services/projectService';
import { useProjectStore } from '../store/useProjectStore';
import type { Project } from '../services/db/adapters/IDatabaseAdapter';

const ArchitectPage: React.FC = () => {
  const storeProjectId = useProjectStore((state) => state.currentProjectId);
  const [pickedProjectId, setPickedProjectId] = useState<string | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [listingFailed, setListingFailed] = useState(false);
  const [selection, setSelection] = useState<ArchitectSelectionPayload | null>(null);

  useEffect(() => {
    document.title = 'Architect - Iacgenie AI';
  }, []);

  // Only hunt for a project list when the session already names one nowhere else.
  useEffect(() => {
    if (storeProjectId || pickedProjectId) return;
    let cancelled = false;
    projectService
      .listProjects()
      .then((list) => {
        if (cancelled) return;
        setProjects(Array.isArray(list) ? list : []);
      })
      .catch((err) => {
        if (cancelled) return;
        setListingFailed(true);
        console.warn('[architect-page] could not list projects:', err);
      });
    return () => {
      cancelled = true;
    };
  }, [storeProjectId, pickedProjectId]);

  const activeProjectId = useMemo(
    () => storeProjectId || pickedProjectId || null,
    [storeProjectId, pickedProjectId]
  );

  return (
    <div className="mx-auto w-full max-w-6xl px-4 py-6 sm:px-6" data-testid="architect-page">
      <header className="mb-5">
        <h1 className="flex items-center gap-2 text-xl font-black text-slate-900 dark:text-slate-50">
          <Compass className="h-5 w-5 text-brand-primary" aria-hidden="true" />
          Architect
        </h1>
        <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
          Compare priced design options before committing a single resource to the plan.
        </p>
      </header>

      {!activeProjectId ? (
        <div className="mb-4 rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-800">
          <label htmlFor="architect-project-picker" className="block text-xs font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">
            <span className="inline-flex items-center gap-1.5">
              <FolderOpen className="h-3.5 w-3.5" aria-hidden="true" />
              Project
            </span>
          </label>
          <select
            id="architect-project-picker"
            data-testid="architect-project-picker"
            aria-label="Select the project to propose designs for"
            value={pickedProjectId || ''}
            onChange={(event) => setPickedProjectId(event.target.value || null)}
            className="mt-1 w-full max-w-sm rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-800 focus:border-brand-primary focus:outline-none focus:ring-1 focus:ring-brand-primary dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
          >
            <option value="">Select a project…</option>
            {projects.map((project) => (
              <option key={project.id} value={project.id}>
                {project.name || project.id}
              </option>
            ))}
          </select>
          {listingFailed ? (
            <p className="mt-2 text-[11px] text-rose-600 dark:text-rose-400">
              Projects could not be loaded — pick one from the top bar instead.
            </p>
          ) : null}
        </div>
      ) : null}

      {activeProjectId ? (
        <ArchitectStage
          projectId={activeProjectId}
          onSelected={(payload) => setSelection(payload)}
        />
      ) : (
        <p
          data-testid="architect-no-project"
          className="rounded-xl border border-dashed border-slate-300 p-8 text-center text-sm text-slate-500 dark:border-slate-700 dark:text-slate-400"
        >
          Choose a project to start designing.
        </p>
      )}

      {selection ? (
        <p
          data-testid="architect-selection-summary"
          className="mt-4 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-xs font-semibold text-emerald-800 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300"
        >
          Selected “{selection.option.title}” ({selection.option.recipe_slug}/
          {selection.option.variant_key}) — hand-off to the Generator is the next stage.
          {selection.persisted ? '' : ' The choice was not persisted by the backend.'}
        </p>
      ) : null}
    </div>
  );
};

export default ArchitectPage;
