// SPDX-License-Identifier: MPL-2.0
/**
 * UX overhaul — Agent Tuning extracted from SettingsPage.
 *
 * Behaviour fixes over the inline version:
 *  - SEEDED from `currentProject.tuningConfig` (fallbacks only when absent)
 *    instead of hardcoded constants that ignored the saved project;
 *  - DIRTY tracking against the seeded snapshot: Save is disabled until
 *    something actually changed (or a project is missing), and an "Unsaved
 *    changes" hint appears while dirty so the parent can guard navigation;
 *  - the save call shape is unchanged (backend persistence of tuningConfig is
 *    a KNOWN separate gap — deliberately not touched here);
 *  - slider gets aria-label/aria-valuetext; select/input share the house
 *    field classes so they no longer look unstyled.
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Sliders } from 'lucide-react';
import { toast } from 'react-hot-toast';
import Button from '../ui/Button';
import { projectService } from '../services/projectService';
import { errorMessage } from './utils/errorMessage';

interface TuningConfigShape {
  maxRetries?: number;
  temperature?: number;
  llmSelection?: string;
}

interface AgentTuningPanelProps {
  projectId: string;
  tuningConfig?: TuningConfigShape | null;
  /** Lets SettingsPage gate tab switches on unsaved edits. */
  onDirtyChange?: (dirty: boolean) => void;
}

const DEFAULTS = { maxRetries: 3, temperature: 0.2, llmSelection: 'gemini-1.5-pro' };

// P1-10 — shared dark-mode input pattern (house tokens).
const FIELD_CLASSES =
  'w-full min-h-[44px] bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 border border-slate-200 dark:border-slate-600 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-brand-primary/40 focus:border-brand-primary transition';

const seedFrom = (config?: TuningConfigShape | null) => ({
  maxRetries: config?.maxRetries ?? DEFAULTS.maxRetries,
  temperature: config?.temperature ?? DEFAULTS.temperature,
  llmSelection: config?.llmSelection ?? DEFAULTS.llmSelection,
});

const AgentTuningPanel: React.FC<AgentTuningPanelProps> = ({ projectId, tuningConfig, onDirtyChange }) => {
  const [seed, setSeed] = useState(() => seedFrom(tuningConfig));
  const [maxRetries, setMaxRetries] = useState(seed.maxRetries);
  const [temperature, setTemperature] = useState(seed.temperature);
  const [llmSelection, setLlmSelection] = useState(seed.llmSelection);
  const [isSaving, setIsSaving] = useState(false);

  // Re-seed when the project's persisted tuning config arrives/changes
  // asynchronously (store hydration after mount).
  const lastSeenConfig = useRef(tuningConfig);
  useEffect(() => {
    if (tuningConfig !== lastSeenConfig.current) {
      lastSeenConfig.current = tuningConfig;
      const next = seedFrom(tuningConfig);
      setSeed(next);
      setMaxRetries(next.maxRetries);
      setTemperature(next.temperature);
      setLlmSelection(next.llmSelection);
    }
  }, [tuningConfig]);

  const dirty =
    maxRetries !== seed.maxRetries ||
    temperature !== seed.temperature ||
    llmSelection !== seed.llmSelection;

  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  // Never leave a stale dirty lock behind when the panel unmounts.
  useEffect(() => () => onDirtyChange?.(false), []); // eslint-disable-line react-hooks/exhaustive-deps

  const handleSave = async () => {
    if (!projectId) {
      toast.error('No project selected');
      return;
    }
    setIsSaving(true);
    try {
      await projectService.updateProject(projectId, {
        tuningConfig: { maxRetries, temperature, llmSelection },
      } as any);
      setSeed({ maxRetries, temperature, llmSelection });
      toast.success('Agent fine-tuning preferences saved successfully!');
    } catch (error) {
      toast.error(errorMessage(error, 'Failed to save tuning configuration'));
    } finally {
      setIsSaving(false);
    }
  };

  const sliderHintClasses = useMemo(
    () => 'flex justify-between text-xs font-medium text-slate-500 dark:text-slate-400 mt-1',
    [],
  );

  return (
    <div className="space-y-6" data-testid="settings-tuning-panel">
      <div className="flex items-center gap-2 mb-4">
        <Sliders className="w-5 h-5 text-brand-primary" aria-hidden="true" />
        <h2 className="text-lg font-bold text-slate-900 dark:text-slate-50">Generator Agent Tuning</h2>
        {dirty && (
          <span className="ml-auto text-xs font-medium text-amber-600 dark:text-amber-400" role="status">
            Unsaved changes
          </span>
        )}
      </div>
      <p className="text-sm text-slate-500 dark:text-slate-400 leading-relaxed">
        Fine-tune the generative parameters and threshold policies of the Iacgenie Orchestrator Agent.
      </p>

      <div className="grid grid-cols-1 md:grid-cols-2 gap-6 mt-4">
        {/* LLM Selection */}
        <div className="flex flex-col gap-2">
          <label htmlFor="agent-tuning-llm" className="text-xs font-semibold text-slate-500 dark:text-slate-400">
            Primary generator LLM
          </label>
          <select
            id="agent-tuning-llm"
            value={llmSelection}
            onChange={(e) => setLlmSelection(e.target.value)}
            className={FIELD_CLASSES}
          >
            <option value="gemini-1.5-pro">Gemini 1.5 Pro (Recommended)</option>
            <option value="gemini-1.5-flash">Gemini 1.5 Flash (Ultra Fast)</option>
            <option value="claude-3.5-sonnet">Claude 3.5 Sonnet</option>
            <option value="gpt-4o">GPT-4o</option>
          </select>
        </div>

        {/* Max Retries */}
        <div className="flex flex-col gap-2">
          <label htmlFor="agent-tuning-retries" className="text-xs font-semibold text-slate-500 dark:text-slate-400">
            Retry policy threshold
          </label>
          <input
            id="agent-tuning-retries"
            type="number"
            min={1}
            max={10}
            value={maxRetries}
            onChange={(e) => setMaxRetries(Number(e.target.value))}
            className={FIELD_CLASSES}
          />
        </div>
      </div>

      {/* Temperature slider */}
      <div className="flex flex-col gap-2 mt-4">
        <div className="flex justify-between items-center">
          <label htmlFor="agent-tuning-temperature" className="text-xs font-semibold text-slate-500 dark:text-slate-400">
            Agent core temperature
          </label>
          <span className="text-sm font-semibold text-brand-primary">{temperature}</span>
        </div>
        <input
          id="agent-tuning-temperature"
          type="range"
          min={0.0}
          max={1.0}
          step={0.05}
          value={temperature}
          onChange={(e) => setTemperature(Number(e.target.value))}
          aria-label="Agent core temperature"
          aria-valuetext={String(temperature)}
          className="w-full h-2 bg-slate-100 dark:bg-slate-700/50 rounded-lg appearance-none cursor-pointer accent-brand-primary"
        />
        <div className={sliderHintClasses}>
          <span>Precise &amp; Strict</span>
          <span>Creative &amp; Broad</span>
        </div>
      </div>

      <div className="pt-4 border-t border-slate-100 dark:border-slate-600 flex justify-end">
        <Button
          variant="primary"
          onClick={() => void handleSave()}
          disabled={!dirty || !projectId}
          isLoading={isSaving}
          className="text-sm font-semibold"
        >
          Save changes
        </Button>
      </div>
    </div>
  );
};

export default AgentTuningPanel;
