// SPDX-License-Identifier: MPL-2.0
/**
 * First-run wizard — EVOLUTION-PLAN §5 U1.1.
 *
 * Four honest steps: create a project, connect a model, run the first
 * generation, optionally wire up Git. Nothing here pretends a step happened:
 * the model step shows the REAL probe verdict (including the endpoint it tried
 * and how to fix it), and skipping simply records what WAS completed.
 */

import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { AlertTriangle, ArrowRight, Check, PlugZap, Sparkles, Github } from 'lucide-react';
import Modal from '../ui/Modal';
import Button from '../ui/Button';
import Input from '../ui/Input';
import { projectService } from '../services/projectService';
import {
  DEFAULT_LOCAL_LLM_BASE_URL,
  invalidateHealthCache,
  probeModelHealth,
  type ModelHealthResult,
} from '../services/llmHealth';
import { useAppStore } from '../store/useAppStore';
import {
  STARTER_GENERATION_PROMPT,
  getCompletedSteps,
  markFirstRunCompleted,
  recordFirstRunStep,
  setStarterPrompt,
  type FirstRunStepId,
} from './firstRunState';

export { resetFirstRun } from './firstRunState';

const STEP_META: { id: FirstRunStepId; label: string; hint: string }[] = [
  { id: 'project', label: 'Create project', hint: 'Everything lives inside a project.' },
  { id: 'connect-model', label: 'Connect LLM', hint: 'Point Iacgenie at a model you can reach.' },
  { id: 'first-generation', label: 'First generation', hint: 'Turn one prompt into code.' },
  { id: 'optional-integrations', label: 'Optional: Git', hint: 'Skippable — you can do this later.' },
];

export interface FirstRunWizardProps {
  isOpen: boolean;
  /** Persisted dismissal (records whichever steps were actually finished). */
  onClose: () => void;
  /** Fired whenever the visible step changes (analytics/tests). */
  onStepChange?: (step: FirstRunStepId) => void;
}

const FirstRunWizard: React.FC<FirstRunWizardProps> = ({ isOpen, onClose, onStepChange }) => {
  const navigate = useNavigate();
  const modelConfigs = useAppStore((state) => state.modelConfigs);

  const [stepIndex, setStepIndex] = useState(0);
  const [stepsDone, setStepsDone] = useState<string[]>(() => getCompletedSteps());
  const [projectName, setProjectName] = useState('');
  const [creatingProject, setCreatingProject] = useState(false);
  const [projectError, setProjectError] = useState<string | null>(null);
  const [probing, setProbing] = useState(false);
  const [health, setHealth] = useState<ModelHealthResult | null>(null);

  const activeConfig = useMemo(() => (Array.isArray(modelConfigs) ? modelConfigs[0] : undefined), [modelConfigs]);
  const endpoint = activeConfig?.base_url || DEFAULT_LOCAL_LLM_BASE_URL;
  const modelLabel = activeConfig?.model_name || activeConfig?.model || '';

  useEffect(() => {
    if (!isOpen) return;
    setStepIndex(0);
    setStepsDone(getCompletedSteps());
    setProjectError(null);
    setHealth(null);
  }, [isOpen]);

  useEffect(() => {
    onStepChange?.(STEP_META[stepIndex].id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stepIndex]);

  const completeStep = useCallback((step: FirstRunStepId) => {
    setStepsDone((prev) => {
      if (prev.includes(step)) return prev;
      recordFirstRunStep(step);
      return [...prev, step];
    });
  }, []);

  const goTo = (next: number) => {
    setStepIndex(Math.max(0, Math.min(STEP_META.length - 1, next)));
  };

  const finish = () => {
    markFirstRunCompleted(stepsDone);
    onClose();
  };

  const skip = () => {
    markFirstRunCompleted(stepsDone);
    onClose();
  };

  const handleCreateProject = async (event: React.FormEvent) => {
    event.preventDefault();
    const name = projectName.trim();
    if (!name) {
      setProjectError('Give the project a name first.');
      return;
    }
    setCreatingProject(true);
    setProjectError(null);
    try {
      // REUSED create-project flow (same service the settings page calls).
      await projectService.createProject({ name });
      completeStep('project');
      goTo(stepIndex + 1);
    } catch (err) {
      setProjectError(err instanceof Error ? err.message : 'Could not create the project. Try again.');
    } finally {
      setCreatingProject(false);
    }
  };

  const handleTestConnection = async () => {
    setProbing(true);
    setHealth(null);
    invalidateHealthCache();
    try {
      const result = await probeModelHealth(endpoint, modelLabel || undefined);
      setHealth(result);
      if (result.ok) completeStep('connect-model');
    } finally {
      setProbing(false);
    }
  };

  const handleOpenGenerator = () => {
    completeStep('first-generation');
    setStarterPrompt(STARTER_GENERATION_PROMPT);
    onClose();
    navigate('/generator');
  };

  const isLast = stepIndex === STEP_META.length - 1;
  const current = STEP_META[stepIndex];

  return (
    <Modal isOpen={isOpen} onClose={finish} title="Get started with Iacgenie" size="lg">
      <div data-testid="first-run-wizard" className="space-y-5">
        {/* Progress dots */}
        <ol className="flex items-center gap-2" aria-label="Setup progress">
          {STEP_META.map((meta, index) => (
            <li key={meta.id} className="flex items-center gap-2">
              <span
                data-testid={`firstrun-dot-${index}`}
                aria-current={index === stepIndex ? 'step' : undefined}
                title={meta.label}
                className={`h-2.5 w-2.5 rounded-full transition-colors ${
                  index === stepIndex
                    ? 'bg-brand-primary'
                    : stepsDone.includes(meta.id)
                      ? 'bg-emerald-500'
                      : 'bg-slate-300 dark:bg-slate-600'
                }`}
              />
              {index < STEP_META.length - 1 && <span className="h-px w-6 bg-slate-200 dark:bg-slate-700" />}
            </li>
          ))}
        </ol>

        <header>
          <h4 className="text-base font-bold text-slate-900 dark:text-slate-50">{current.label}</h4>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">{current.hint}</p>
        </header>

        {/* Step 1 — create project */}
        {current.id === 'project' && (
          <form data-testid="firstrun-step-project" onSubmit={handleCreateProject} className="space-y-3">
            <Input
              label="Project name"
              id="firstrun-project-name"
              data-testid="firstrun-project-name"
              value={projectName}
              onChange={(e) => setProjectName(e.target.value)}
              placeholder="payments-platform"
              autoComplete="off"
            />
            {projectError && (
              <p data-testid="firstrun-project-error" className="text-sm text-red-600 dark:text-red-400">
                {projectError}
              </p>
            )}
            <button
              type="submit"
              data-testid="firstrun-create-project"
              disabled={creatingProject}
              className="text-sm font-semibold text-brand-primary hover:underline disabled:opacity-60"
            >
              {creatingProject ? 'Creating…' : 'Create and continue'}
            </button>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              Already have one?{' '}
              <button
                type="button"
                className="font-semibold text-brand-primary hover:underline"
                onClick={() => {
                  markFirstRunCompleted(stepsDone);
                  onClose();
                  navigate('/settings');
                }}
              >
                Pick an existing project
              </button>
            </p>
          </form>
        )}

        {/* Step 2 — connect LLM */}
        {current.id === 'connect-model' && (
          <div data-testid="firstrun-step-connect-model" className="space-y-3">
            <div className="rounded-lg border border-slate-200 dark:border-slate-700 p-3">
              <p className="text-xs uppercase tracking-wide text-slate-600 dark:text-slate-400">Endpoint</p>
              <p data-testid="firstrun-endpoint" className="text-sm font-mono text-slate-800 dark:text-slate-200 break-all">
                {endpoint}
              </p>
              <p className="text-xs text-slate-500 dark:text-slate-400 mt-1">
                Change it any time under Project Settings → AI Models.
              </p>
            </div>

            <Button variant="secondary" size="sm" onClick={handleTestConnection} data-testid="firstrun-test-connection">
              {probing ? 'Testing…' : 'Test connection'}
            </Button>

            {probing && <p className="text-sm text-slate-500 dark:text-slate-400">Checking the provider…</p>}

            {health && !health.ok && (
              <div
                data-testid="firstrun-health-failure"
                className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-800 dark:bg-red-950/30 dark:text-red-300"
              >
                <p className="flex items-center gap-2 font-semibold">
                  <AlertTriangle className="h-4 w-4" /> Can’t reach your model provider
                </p>
                <p className="mt-1 break-all">{health.detail}</p>
                <p className="mt-2">
                  Tried <span className="font-mono">{health.url || endpoint}</span>. Start the local model server on that
                  address (for example <span className="font-mono">{DEFAULT_LOCAL_LLM_BASE_URL}</span>) or pick another
                  model in Project Settings → AI Models.
                </p>
              </div>
            )}

            {health && health.ok && (
              <p data-testid="firstrun-health-success" className="flex items-center gap-2 text-sm text-emerald-700 dark:text-emerald-400">
                <Check className="h-4 w-4" /> Connected — {health.detail}
              </p>
            )}
          </div>
        )}

        {/* Step 3 — first generation */}
        {current.id === 'first-generation' && (
          <div data-testid="firstrun-step-first-generation" className="space-y-3">
            <p className="text-sm text-slate-600 dark:text-slate-300">
              Starter prompt — the generator opens pre-filled with it:
            </p>
            <blockquote
              data-testid="firstrun-starter-prompt"
              className="rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/60 p-3 text-sm italic text-slate-700 dark:text-slate-300"
            >
              “{STARTER_GENERATION_PROMPT}”
            </blockquote>
            <Button variant="primary" size="sm" onClick={handleOpenGenerator} data-testid="firstrun-open-generator">
              <Sparkles className="h-4 w-4 mr-2" /> Open the generator
            </Button>
          </div>
        )}

        {/* Step 4 — optional integrations */}
        {current.id === 'optional-integrations' && (
          <div data-testid="firstrun-step-optional-integrations" className="space-y-3">
            <p className="text-sm text-slate-600 dark:text-slate-300">
              Push generated code straight to a repository. Entirely optional — skip it and wire Git up later.
            </p>
            <button
              type="button"
              onClick={() => {
                completeStep('optional-integrations');
                markFirstRunCompleted(stepsDone);
                onClose();
                navigate('/settings/git');
              }}
              data-testid="firstrun-open-git"
              className="flex items-center gap-2 text-sm font-semibold text-brand-primary hover:underline"
            >
              <Github className="h-4 w-4" /> Connect a repository
            </button>
          </div>
        )}

        {/* Controls */}
        <footer className="flex items-center justify-between gap-3 pt-2 border-t border-slate-100 dark:border-slate-700">
          <button
            type="button"
            onClick={skip}
            data-testid="firstrun-skip"
            className="text-sm font-semibold text-slate-500 hover:text-slate-700 dark:hover:text-slate-200"
          >
            Skip for now
          </button>
          <div className="flex items-center gap-2">
            <Button
              variant="secondary"
              size="sm"
              onClick={() => goTo(stepIndex - 1)}
              disabled={stepIndex === 0}
              data-testid="firstrun-back"
            >
              Back
            </Button>
            {!isLast && (
              <Button variant="primary" size="sm" onClick={() => goTo(stepIndex + 1)} data-testid="firstrun-next">
                Next <ArrowRight className="h-4 w-4 ml-2" />
              </Button>
            )}
            {isLast && (
              <Button variant="primary" size="sm" onClick={finish} data-testid="firstrun-finish">
                <PlugZap className="h-4 w-4 mr-2" /> Finish setup
              </Button>
            )}
          </div>
        </footer>
      </div>
    </Modal>
  );
};

export default FirstRunWizard;
