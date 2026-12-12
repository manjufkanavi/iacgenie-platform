// SPDX-License-Identifier: MPL-2.0
/**
 * Shell "model pill" with a live health dot (EVOLUTION-PLAN §5 U1.2, P0.4 FIX A).
 * Green = provider answered, red = unreachable, grey = NOT CONFIGURED or never probed.
 * Clicking opens the EXISTING model configuration panel — this component only
 * observes and routes; it never re-implements configuration.
 *
 * STATE MACHINE (P0.4): the pill learns config presence by fetching ONCE per
 * project via `modelConfigService.listModelConfigs(projectId)` and keeping the
 * result in LOCAL state, mirrored best-effort into the store for other
 * consumers. The health probe fires ONLY when a config actually exists —
 * zero probes otherwise (no more silent :8000 fallback next to a
 * "No model configured" label).
 */

import React, { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Brain } from 'lucide-react';
import {
  DEFAULT_LOCAL_LLM_BASE_URL,
  probeModelHealth,
  type ModelHealthResult,
} from '../services/llmHealth';
import { modelConfigService } from '../services/modelConfigService';
import { useAppStore, type ModelConfig } from '../store/useAppStore';

type DotState = 'unknown' | 'ok' | 'unreachable';

type ConfigState = 'no-project' | 'loading' | 'none' | 'some' | 'error';

const DOT_CLASSES: Record<DotState, string> = {
  unknown: 'bg-slate-400 dark:bg-slate-500',
  ok: 'bg-emerald-500',
  unreachable: 'bg-red-500',
};

/** Neutral-state copy — honest about NOT knowing (or lacking) any health. */
const NEUTRAL_TOOLTIP: Record<Exclude<ConfigState, 'some'>, string> = {
  'no-project': 'Select a project, then connect an AI model in Settings → AI Models.',
  loading: 'Checking model configuration…',
  none: 'No AI model connected for this project yet — open Settings → AI Models to connect one.',
  error: 'Could not load model configurations — click to open Settings → AI Models.',
};

export interface ModelHealthPillProps {
  /** Overrides the model shown/probed (defaults to the project's config). */
  model?: string;
  baseUrl?: string | null;
  /** Alert-only mode (UX7): paint nothing while health is 'ok'; reappear on regression. */
  hideWhenHealthy?: boolean;
}

const ModelHealthPill: React.FC<ModelHealthPillProps> = ({ model, baseUrl, hideWhenHealthy = false }) => {
  const navigate = useNavigate();
  const currentProject = useAppStore((state) => state.currentProject);
  const projectId = currentProject?.id;

  // Props override (documented API): if either prop is passed, treat the model
  // as configured — skip the config fetch and probe directly.
  const overridden = Boolean(model || baseUrl);

  const [configs, setConfigs] = useState<ModelConfig[]>([]);
  const [configState, setConfigState] = useState<ConfigState>(
    overridden ? 'some' : projectId ? 'loading' : 'no-project',
  );
  const [result, setResult] = useState<ModelHealthResult | null>(null);
  const [showTooltip, setShowTooltip] = useState(false);

  // Local verdict source: the pill's OWN fetch result (a later store overwrite
  // — e.g. GeneratorUI clearing modelConfigs on failure — can never flip it).
  const activeConfig = configs.length > 0 ? configs[0] : undefined;

  // Config fetch: once per project switch. Successes mirror into the store
  // best-effort (precedent: GeneratorUI); we deliberately do NOT use
  // store.fetchModelConfigs because it writes modelConfigError on failure.
  useEffect(() => {
    if (overridden) return;
    let cancelled = false;
    if (!projectId) {
      setConfigs([]);
      setResult(null);
      setConfigState('no-project');
      return;
    }
    setResult(null);
    setConfigState('loading');
    modelConfigService
      .listModelConfigs(projectId)
      .then((list) => {
        if (cancelled) return;
        // The service normalizes `model_name`; widen to the store shape (the
        // mirror is best-effort — the pill itself only reads model_name/base_url).
        const arr = (Array.isArray(list) ? list : []) as unknown as ModelConfig[];
        setConfigs(arr);
        if (arr.length > 0) {
          // Best-effort mirror for other consumers; NEVER surfaces errors.
          useAppStore.setState({ modelConfigs: arr });
          setConfigState('some');
        } else {
          setConfigState('none');
        }
      })
      .catch(() => {
        // Never claim health without knowing: an unreadable config list is
        // "unknown", not "healthy" and not "broken".
        if (cancelled) return;
        setConfigs([]);
        setResult(null);
        setConfigState('error');
      });
    return () => {
      cancelled = true;
    };
  }, [projectId, overridden]);

  const effectiveModel = model || activeConfig?.model_name || '';
  // The `|| DEFAULT_LOCAL_LLM_BASE_URL` fallback now only applies when a
  // config EXISTS (with an empty base_url) or the caller overrode the props.
  const effectiveBase = baseUrl || activeConfig?.base_url || DEFAULT_LOCAL_LLM_BASE_URL;

  // Probe effect — the core invariant: runs ONLY when a config exists.
  useEffect(() => {
    if (!overridden && configState !== 'some') {
      setResult(null);
      return;
    }
    let cancelled = false;
    // Fire-and-forget: the pill must never block paint, and results are cached.
    void probeModelHealth(effectiveBase, effectiveModel || undefined).then((probe) => {
      if (!cancelled) setResult(probe);
    });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [overridden, configState, effectiveBase, effectiveModel]);

  const isConfigured = overridden || configState === 'some';
  const dotState: DotState = !isConfigured || result === null ? 'unknown' : result.ok ? 'ok' : 'unreachable';
  const tooltip = !isConfigured
    ? NEUTRAL_TOOLTIP[configState]
    : result === null
      ? `Not probed yet · default endpoint ${effectiveBase}`
      : `${result.detail}${result.statusCode ? ` · HTTP ${result.statusCode}` : ''}`;
  const ariaLabel = isConfigured
    ? `AI model health: ${dotState}. ${tooltip}`
    : `AI model health: not configured. ${tooltip}`;
  const label = isConfigured ? (effectiveModel || 'Unknown model') : 'No model';

  // UX7: opt-in alert-only rendering. The component stays MOUNTED (config
  // fetch + probe lifecycle untouched); it merely paints nothing when healthy.
  if (hideWhenHealthy && dotState === 'ok') return null;

  return (
    <div className="relative hidden lg:block">
      <button
        type="button"
        data-testid="model-health-pill"
        data-health={dotState}
        data-config-state={overridden ? 'some' : configState}
        aria-label={ariaLabel}
        onMouseEnter={() => setShowTooltip(true)}
        onMouseLeave={() => setShowTooltip(false)}
        onFocus={() => setShowTooltip(true)}
        onBlur={() => setShowTooltip(false)}
        onClick={() => navigate('/settings/model-config')}
        className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg border border-slate-200 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-700 text-xs font-semibold text-slate-600 dark:text-slate-300 transition"
      >
        <span
          data-testid="model-health-dot"
          data-health={dotState}
          className={`h-2 w-2 rounded-full ${DOT_CLASSES[dotState]}`}
          aria-hidden="true"
        />
        <Brain className="h-3.5 w-3.5 text-slate-400" />
        <span className="max-w-[140px] truncate">{label}</span>
      </button>
      {showTooltip && (
        <div
          role="tooltip"
          data-testid="model-health-tooltip"
          className="absolute right-0 top-full mt-2 w-72 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 p-2.5 text-xs text-slate-600 dark:text-slate-300 shadow-lg break-words z-50"
        >
          {tooltip}
        </div>
      )}
    </div>
  );
};

export default ModelHealthPill;
