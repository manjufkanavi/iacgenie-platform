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
 * Generator can embed the same stage later. What the page DOES own:
 *   - the house PageHeader (title/subtitle live in ONE place),
 *   - DIAGRAM-FIRST proposal presentation: every design proposal renders as a
 *     card whose top strip is a visual architecture sketch (Cloud -> VPC ->
 *     Subnets -> Instances), with price below, Best Value / Recommended badges
 *     and a +/-per-month delta against the cheapest/most expensive option,
 *   - SEND TO GENERATOR: committing a design hands off to /generator with the
 *     choice pre-filled through URL params (`recipe`, `variant`, `session`).
 */
import React, { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  ArrowRight,
  Cloud,
  FolderOpen,
  LayoutGrid,
  Network,
  Send,
  Server,
} from 'lucide-react';
import PageHeader from '../layout/PageHeader';
import ArchitectStage from '../pipeline/ArchitectStage';
import type { ArchitectSelectionPayload } from '../pipeline/ArchitectStage';
import { projectService } from '../services/projectService';
import { useProjectStore } from '../store/useProjectStore';
import type { Project } from '../services/db/adapters/IDatabaseAdapter';

/** One node in the schematic architecture strip at the top of a proposal card. */
const DiagramNode: React.FC<{ icon: React.ReactNode; label: string }> = ({ icon, label }) => (
  <div className="flex flex-col items-center gap-1">
    <span className="flex h-9 w-9 items-center justify-center rounded-lg border border-slate-200 bg-white text-brand-primary shadow-sm dark:border-slate-600 dark:bg-slate-700">
      {icon}
    </span>
    <span className="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
      {label}
    </span>
  </div>
);

/**
 * VISUAL ARCHITECTURE SKETCH - Lucide icons arranged to suggest the shape of a
 * deployment: Cloud -> VPC -> Subnets -> Instances, wired with connector lines.
 * Real diagram rendering is out of scope; this strip gives every proposal a
 * recognizable silhouette before the reader spends a second on the numbers.
 */
const ProposalDiagram: React.FC<{ testId?: string }> = ({ testId }) => (
  <div
    data-testid={testId}
    aria-hidden="true"
    className="h-32 w-full bg-slate-50 dark:bg-slate-800 rounded-t-xl flex items-center justify-center gap-1 px-4"
  >
    <DiagramNode icon={<Cloud className="h-4 w-4" />} label="Cloud" />
    <span className="mt-[-14px] h-px w-5 bg-slate-300 dark:bg-slate-600" />
    <DiagramNode icon={<Network className="h-4 w-4" />} label="VPC" />
    <span className="mt-[-14px] h-px w-5 bg-slate-300 dark:bg-slate-600" />
    <DiagramNode icon={<LayoutGrid className="h-4 w-4" />} label="Subnets" />
    <span className="mt-[-14px] h-px w-5 bg-slate-300 dark:bg-slate-600" />
    <DiagramNode icon={<Server className="h-4 w-4" />} label="Instances" />
  </div>
);

interface ProposalPreview {
  id: string;
  title: string;
  recipeSlug: string;
  variantKey: string;
  monthlyUsd: number;
  blurb: string;
  badge: 'Best Value' | 'Recommended' | null;
}

// Empty-state SAMPLE proposals: not real quotes, just a picture of what the
// Architect returns once a project is chosen and a workload is described.
const SAMPLE_PROPOSALS: ProposalPreview[] = [
  {
    id: 'sample-cheap',
    title: 'Budget single-node',
    recipeSlug: 'budget-single-node',
    variantKey: 'small',
    monthlyUsd: 42,
    blurb: 'One instance, one subnet. Cheapest way to prove the workload runs.',
    badge: 'Best Value',
  },
  {
    id: 'sample-balanced',
    title: 'Balanced two-AZ',
    recipeSlug: 'balanced-two-az',
    variantKey: 'medium',
    monthlyUsd: 96,
    blurb: 'Two subnets across AZs behind a load balancer. The sensible default.',
    badge: 'Recommended',
  },
  {
    id: 'sample-resilient',
    title: 'Resilient multi-region',
    recipeSlug: 'resilient-multi-region',
    variantKey: 'large',
    monthlyUsd: 210,
    blurb: 'Replicated instances and failover. Strongest durability, highest bill.',
    badge: null,
  },
];

const usd = (amount: number): string =>
  new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(amount);

const ArchitectPage: React.FC = () => {
  const navigate = useNavigate();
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

  /** SEND TO GENERATOR - carry the chosen design over via URL params. */
  const sendToGenerator = (design: { recipeSlug?: string | null; variantKey?: string | null; sessionId?: string | null }) => {
    const params = new URLSearchParams();
    params.set('from', 'architect');
    if (design.recipeSlug) params.set('recipe', design.recipeSlug);
    if (design.variantKey) params.set('variant', design.variantKey);
    if (design.sessionId) params.set('session', design.sessionId);
    navigate(`/generator?${params.toString()}`);
  };

  const sampleCheapest = Math.min(...SAMPLE_PROPOSALS.map((p) => p.monthlyUsd));
  const sampleDearest = Math.max(...SAMPLE_PROPOSALS.map((p) => p.monthlyUsd));

  return (
    <div className="mx-auto w-full max-w-6xl px-4 py-6 sm:px-6" data-testid="architect-page">
      <PageHeader
        title="Architecture Designer"
        subtitle="Describe a workload, compare priced design proposals side by side, then hand the winner to the Generator - before a single resource is committed to the plan."
      />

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
            <p className="mt-2 text-xs text-rose-600 dark:text-rose-400">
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
        // EMPTY STATE - never a bare prompt: show what the output LOOKS like so
        // the reader knows exactly what choosing a project unlocks.
        <section
          data-testid="architect-no-project"
          aria-label="Sample proposal preview"
          className="rounded-xl border border-dashed border-slate-300 p-6 dark:border-slate-700 space-y-4"
        >
          <p className="text-center text-sm text-slate-500 dark:text-slate-400">
            Choose a project to start designing. Here is a preview of what the proposals look like:
          </p>
          <div className="grid grid-cols-1 gap-4 md:grid-cols-3" data-testid="architect-sample-proposals">
            {SAMPLE_PROPOSALS.map((proposal) => {
              const delta = proposal.monthlyUsd - sampleCheapest;
              const vsDearest = proposal.monthlyUsd - sampleDearest;
              return (
                <article
                  key={proposal.id}
                  data-testid={`architect-sample-card-${proposal.id}`}
                  className="flex flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm transition-all duration-200 hover:-translate-y-1 hover:shadow-lg dark:border-slate-700 dark:bg-slate-800"
                >
                  <div className="relative">
                    <ProposalDiagram testId={`architect-sample-diagram-${proposal.id}`} />
                    {proposal.badge ? (
                      <span
                        data-testid={`architect-sample-badge-${proposal.id}`}
                        className={`absolute right-2 top-2 rounded-full px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide text-white ${
                          proposal.badge === 'Best Value' ? 'bg-emerald-600' : 'bg-brand-primary'
                        }`}
                      >
                        {proposal.badge}
                      </span>
                    ) : null}
                  </div>
                  <div className="flex flex-1 flex-col gap-2 p-4">
                    <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-50">{proposal.title}</h3>
                    <p className="text-xs text-slate-500 dark:text-slate-400">{proposal.blurb}</p>
                    <p className="text-lg font-black text-slate-900 dark:text-slate-50">
                      {usd(proposal.monthlyUsd)}
                      <span className="ml-1 text-xs font-medium text-slate-500 dark:text-slate-400">/mo est.</span>
                    </p>
                    <p className="text-xs font-semibold text-slate-500 dark:text-slate-400" data-testid={`architect-sample-delta-${proposal.id}`}>
                      {delta === 0
                        ? `baseline — ${usd(Math.abs(vsDearest))}/mo below the most expensive`
                        : `+${usd(delta)}/mo vs cheapest`}
                    </p>
                    <button
                      type="button"
                      data-testid={`architect-sample-send-${proposal.id}`}
                      onClick={() =>
                        sendToGenerator({
                          recipeSlug: proposal.recipeSlug,
                          variantKey: proposal.variantKey,
                        })
                      }
                      className="mt-auto inline-flex items-center justify-center gap-1.5 rounded-lg border border-brand-primary px-3 py-2 text-xs font-bold text-brand-primary hover:bg-brand-primary/10 focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary"
                    >
                      <Send className="h-3.5 w-3.5" aria-hidden="true" />
                      Send to Generator
                      <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
        </section>
      )}

      {selection ? (
        <div
          data-testid="architect-selection-summary"
          className="mt-4 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 dark:border-emerald-800 dark:bg-emerald-950/40"
        >
          <p className="text-xs font-semibold text-emerald-800 dark:text-emerald-300">
            Selected “{selection.option.title}” ({selection.option.recipe_slug}/
            {selection.option.variant_key})
            {selection.persisted ? '' : ' — the choice was not persisted by the backend.'}
          </p>
          <button
            type="button"
            data-testid="architect-send-to-generator"
            onClick={() =>
              sendToGenerator({
                recipeSlug: selection.option.recipe_slug,
                variantKey: selection.option.variant_key,
                sessionId: selection.session_id,
              })
            }
            className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-2 text-xs font-bold text-white hover:brightness-110 focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary"
          >
            <Send className="h-3.5 w-3.5" aria-hidden="true" />
            Send to Generator
            <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      ) : null}
    </div>
  );
};

export default ArchitectPage;
