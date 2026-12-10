// SPDX-License-Identifier: MPL-2.0
/**
 * The Architect stage: describe what you want, get priced designs, pick one
 * (EVOLUTION-PLAN F3.5).
 *
 * FLOW
 * ----
 * prompt ──▶ POST /api/architect/sessions ──▶ option cards ──▶ compare table (opt-in)
 *                                                  │
 *                                            "Select this design"
 *                                                  ▼
 *                                   POST …/select ──▶ onSelected(payload)
 *
 * STATES ARE NAMED, NOT GUESSED
 * ----------------------------
 * `idle` (nothing asked yet) · `consulting` (spinner + "Consulting the Architect…")
 * · `ready` (cards, possibly EMPTY - which is stated as such) · `failed` (an honest
 * message plus a Retry that re-runs the SAME prompt). A failed proposal never renders
 * as an empty grid: silence looks like "the Architect considered your idea and found
 * it unworthy", which is a different sentence from "the service errored".
 *
 * SELECTION IS SERIALISED
 * ----------------------
 * While one selection posts, every select button is disabled. Two concurrent picks
 * would race the backend's "session moved to selected" transition and leave the UI
 * pointing at whichever promise settled last.
 *
 * HONESTY FLAGS SURFACE
 * --------------------
 * `persisted: false` on a proposal (no database behind the API) draws a warning strip:
 * the designs are real, the durability is not.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import toast from 'react-hot-toast';
import {
  AlertOctagon,
  Compass,
  GitCompareArrows,
  LayoutGrid,
  RotateCcw,
  SlidersHorizontal,
} from 'lucide-react';
import clsx from 'clsx';
import Spinner from '../ui/Spinner';
import ArchitectOptionCard from './ArchitectOptionCard';
import ArchitectCompareTable from './ArchitectCompareTable';
import AssumptionsDrawer from './AssumptionsDrawer';
import { createArchitectSession, listRecipes, selectOption } from '../services/architectService';
import type {
  ArchitectOption,
  ProposalResponse,
  SelectedOptionResponse,
} from '../services/architectService';

/** What the surrounding page learns when a design is committed. */
export interface ArchitectSelectionPayload {
  session_id: string;
  option_id: string;
  option: ArchitectOption;
  /** Raw backend reply (files + normalized params), null when it could not be read. */
  response: SelectedOptionResponse | null;
  /** Whether the backend claimed to have stored the choice. */
  persisted: boolean;
}

type Phase = 'idle' | 'consulting' | 'ready' | 'failed';

export interface ArchitectStageProps {
  projectId: string;
  onSelected?: (payload: ArchitectSelectionPayload) => void;
  className?: string;
}

const priceStampFor = (proposal: ProposalResponse | null, option: ArchitectOption): string | null => {
  const fromOption = option?.prices_as_of;
  if (typeof fromOption === 'string' && fromOption) return fromOption;
  const quoted = (option?.cost_breakdown as Record<string, unknown> | null)?.quote as
    | Record<string, unknown>
    | undefined;
  const fromQuote = quoted?.prices_as_of;
  if (typeof fromQuote === 'string' && fromQuote) return fromQuote;
  const fromProposal = proposal?.prices_as_of;
  return typeof fromProposal === 'string' && fromProposal ? fromProposal : null;
};

export const ArchitectStage: React.FC<ArchitectStageProps> = ({
  projectId,
  onSelected,
  className = '',
}) => {
  const [prompt, setPrompt] = useState('');
  const [phase, setPhase] = useState<Phase>('idle');
  const [failure, setFailure] = useState<string | null>(null);
  const [proposal, setProposal] = useState<ProposalResponse | null>(null);
  const [comparing, setComparing] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [selectedOptionId, setSelectedOptionId] = useState<string | null>(null);
  const [pendingOptionId, setPendingOptionId] = useState<string | null>(null);
  const [recipeCount, setRecipeCount] = useState<number | null>(null);

  // The recipe catalog is context, not a dependency: a catalog hiccup must never
  // block a proposal, so the failure is logged quietly and the count stays null.
  useEffect(() => {
    let cancelled = false;
    listRecipes()
      .then((recipes) => {
        if (!cancelled) setRecipeCount(Array.isArray(recipes) ? recipes.length : 0);
      })
      .catch((err) => {
        console.debug('[architect-stage] recipe catalog unavailable:', err);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const options = useMemo<ArchitectOption[]>(() => proposal?.options || [], [proposal]);

  const runProposal = useCallback(
    async (text: string) => {
      const cleaned = String(text || '').trim();
      if (!cleaned) {
        setFailure('Describe the workload first — the Architect will not guess at nothing.');
        setPhase('failed');
        return;
      }
      setPhase('consulting');
      setFailure(null);
      setComparing(false);
      setSelectedOptionId(null);
      try {
        const response = await createArchitectSession(projectId, cleaned);
        setProposal(response);
        setPhase('ready');
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        setProposal(null);
        setFailure(message);
        setPhase('failed');
        console.warn('[architect-stage] proposal failed:', message);
      }
    },
    [projectId]
  );

  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    void runProposal(prompt);
  };

  const handleSelect = useCallback(
    async (option: ArchitectOption) => {
      const sessionId = proposal?.session_id;
      if (!sessionId || pendingOptionId) return;
      setPendingOptionId(option.id);
      try {
        const response = await selectOption(sessionId, option.id);
        setSelectedOptionId(option.id);
        toast.success(`Selected “${option.title}”.`);
        onSelected?.({
          session_id: sessionId,
          option_id: option.id,
          option,
          response,
          persisted: response?.persisted === true,
        });
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        toast.error(message);
        console.warn('[architect-stage] selection failed:', message);
      } finally {
        setPendingOptionId(null);
      }
    },
    [proposal, pendingOptionId, onSelected]
  );

  const notPersisted = Boolean(proposal) && proposal?.persisted === false;

  return (
    <section
      data-testid="architect-stage"
      aria-label="Architect stage"
      className={clsx('flex flex-col gap-4', className)}
    >
      <header className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm dark:border-slate-700 dark:bg-slate-800">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 className="flex items-center gap-2 text-base font-bold text-slate-900 dark:text-slate-50">
              <Compass className="h-4 w-4 text-brand-primary" aria-hidden="true" />
              Architect
            </h2>
            <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
              Describe the workload. The Architect shortlists curated recipes, renders each
              variant, validates it structurally and prices what the catalogue knows.
              {recipeCount === null
                ? ''
                : ` ${recipeCount} recipe${recipeCount === 1 ? '' : 's'} in the catalog.`}
            </p>
          </div>
          <button
            type="button"
            onClick={() => setDrawerOpen(true)}
            aria-label="Edit usage assumptions"
            data-testid="open-assumptions"
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-2 text-xs font-bold text-slate-600 hover:border-brand-primary hover:text-brand-primary dark:border-slate-700 dark:text-slate-300"
          >
            <SlidersHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
            Usage assumptions
          </button>
        </div>

        <form onSubmit={handleSubmit} className="mt-4 space-y-3">
          <textarea
            value={prompt}
            onChange={(event) => setPrompt(event.target.value)}
            rows={3}
            placeholder="e.g. Serverless API for a photo thumbnailer with nightly batch reports"
            aria-label="Describe the architecture you want"
            data-testid="architect-prompt"
            className="w-full resize-y rounded-xl border border-slate-200 bg-white px-3 py-2 text-sm text-slate-800 placeholder:text-slate-400 focus:border-brand-primary focus:outline-none focus:ring-1 focus:ring-brand-primary dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
          />
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="submit"
              disabled={phase === 'consulting' || !prompt.trim()}
              aria-label="Propose designs"
              data-testid="propose-button"
              className="inline-flex items-center gap-2 rounded-lg bg-brand-primary px-4 py-2 text-xs font-bold text-white hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {phase === 'consulting' ? <Spinner size="xs" /> : <Compass className="h-3.5 w-3.5" aria-hidden="true" />}
              Propose designs
            </button>
            {options.length ? (
              <button
                type="button"
                onClick={() => setComparing((value) => !value)}
                aria-label={comparing ? 'Show option cards' : 'Compare designs in a table'}
                aria-pressed={comparing}
                data-testid="toggle-compare"
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-2 text-xs font-bold text-slate-600 hover:border-brand-primary hover:text-brand-primary dark:border-slate-700 dark:text-slate-300"
              >
                {comparing ? (
                  <LayoutGrid className="h-3.5 w-3.5" aria-hidden="true" />
                ) : (
                  <GitCompareArrows className="h-3.5 w-3.5" aria-hidden="true" />
                )}
                {comparing ? 'Cards' : 'Compare'}
              </button>
            ) : null}
          </div>
        </form>
      </header>

      {notPersisted ? (
        <p
          data-testid="persisted-warning"
          className="flex items-start gap-2 rounded-xl border border-amber-300 bg-amber-50 px-3 py-2 text-[11px] font-semibold text-amber-800 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-300"
        >
          <AlertOctagon className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          This proposal was not persisted — the API answered from its process cache, so
          refreshing may lose these designs.
        </p>
      ) : null}

      {phase === 'consulting' ? (
        <div
          data-testid="architect-loading"
          role="status"
          className="flex items-center justify-center gap-3 rounded-2xl border border-dashed border-slate-300 bg-white/60 p-10 text-sm text-slate-500 dark:border-slate-700 dark:bg-slate-800/40 dark:text-slate-400"
        >
          <Spinner size="md" />
          Consulting the Architect…
        </div>
      ) : null}

      {phase === 'failed' ? (
        <div
          data-testid="architect-error"
          role="alert"
          className="rounded-2xl border border-rose-200 bg-rose-50 p-5 dark:border-rose-900 dark:bg-rose-950/30"
        >
          <h3 className="flex items-center gap-2 text-sm font-bold text-rose-700 dark:text-rose-300">
            <AlertOctagon className="h-4 w-4" aria-hidden="true" />
            The Architect could not produce designs
          </h3>
          <p className="mt-1 text-xs text-rose-700 dark:text-rose-300" data-testid="architect-error-message">
            {failure || 'The proposal request failed.'}
          </p>
          <button
            type="button"
            onClick={() => void runProposal(prompt)}
            aria-label="Retry proposing designs"
            data-testid="retry-button"
            className="mt-3 inline-flex items-center gap-1.5 rounded-lg border border-rose-300 px-3 py-2 text-xs font-bold text-rose-700 hover:bg-rose-100 dark:border-rose-800 dark:text-rose-300 dark:hover:bg-rose-950/60"
          >
            <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
            Retry
          </button>
        </div>
      ) : null}

      {phase === 'idle' ? (
        <div
          data-testid="architect-empty"
          className="rounded-2xl border border-dashed border-slate-300 bg-white/60 p-10 text-center text-sm text-slate-500 dark:border-slate-700 dark:bg-slate-800/40 dark:text-slate-400"
        >
          Nothing proposed yet. Describe a workload above and press “Propose designs”.
        </div>
      ) : null}

      {phase === 'ready' && !options.length ? (
        <div
          data-testid="architect-no-options"
          className="rounded-2xl border border-dashed border-slate-300 bg-white/60 p-10 text-center text-sm text-slate-500 dark:border-slate-700 dark:bg-slate-800/40 dark:text-slate-400"
        >
          The Architect returned no designs for that prompt — try describing the workload
          differently.
        </div>
      ) : null}

      {phase === 'ready' && options.length ? (
        comparing ? (
          <ArchitectCompareTable
            options={options}
            selectedId={selectedOptionId}
            onSelect={(option) => void handleSelect(option)}
          />
        ) : (
          <div
            data-testid="architect-grid"
            className="grid grid-cols-1 gap-4 lg:grid-cols-2 xl:grid-cols-3"
          >
            {options.map((option) => (
              <ArchitectOptionCard
                key={option.id}
                option={option}
                pricesAsOf={priceStampFor(proposal, option)}
                selected={selectedOptionId === option.id}
                disabled={Boolean(pendingOptionId) && pendingOptionId !== option.id}
                selecting={pendingOptionId === option.id}
                onSelect={(chosen) => void handleSelect(chosen)}
              />
            ))}
          </div>
        )
      ) : null}

      <AssumptionsDrawer
        open={drawerOpen}
        projectId={projectId}
        onClose={() => setDrawerOpen(false)}
      />
    </section>
  );
};

export default ArchitectStage;
