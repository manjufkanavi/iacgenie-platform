// SPDX-License-Identifier: MPL-2.0
/**
 * Shell "model pill" with a live health dot (EVOLUTION-PLAN §5 U1.2).
 * Green = provider answered, red = unreachable, grey = never probed yet.
 * Clicking opens the EXISTING model configuration panel — this component only
 * observes and routes; it never re-implements configuration.
 */

import React, { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Brain } from 'lucide-react';
import {
  DEFAULT_LOCAL_LLM_BASE_URL,
  probeModelHealth,
  type ModelHealthResult,
} from '../services/llmHealth';
import { useAppStore } from '../store/useAppStore';

type DotState = 'unknown' | 'ok' | 'unreachable';

const DOT_CLASSES: Record<DotState, string> = {
  unknown: 'bg-slate-400 dark:bg-slate-500',
  ok: 'bg-emerald-500',
  unreachable: 'bg-red-500',
};

export interface ModelHealthPillProps {
  /** Overrides the model shown/probed (defaults to the project's config). */
  model?: string;
  baseUrl?: string | null;
}

const ModelHealthPill: React.FC<ModelHealthPillProps> = ({ model, baseUrl }) => {
  const navigate = useNavigate();
  const modelConfigs = useAppStore((state) => state.modelConfigs);
  const [result, setResult] = useState<ModelHealthResult | null>(null);
  const [showTooltip, setShowTooltip] = useState(false);

  const activeConfig = Array.isArray(modelConfigs) ? modelConfigs[0] : undefined;
  const effectiveModel = model || activeConfig?.model_name || activeConfig?.model || '';
  const effectiveBase = baseUrl || activeConfig?.base_url || DEFAULT_LOCAL_LLM_BASE_URL;

  useEffect(() => {
    let cancelled = false;
    // Fire-and-forget: the pill must never block paint, and results are cached.
    void probeModelHealth(effectiveBase, effectiveModel || undefined).then((probe) => {
      if (!cancelled) setResult(probe);
    });
    return () => {
      cancelled = true;
    };
  }, [effectiveBase, effectiveModel]);

  const state: DotState = result === null ? 'unknown' : result.ok ? 'ok' : 'unreachable';
  const tooltip =
    result === null
      ? `Not probed yet · default endpoint ${effectiveBase}`
      : `${result.detail}${result.statusCode ? ` · HTTP ${result.statusCode}` : ''}`;

  return (
    <div className="relative hidden lg:block">
      <button
        type="button"
        data-testid="model-health-pill"
        data-health={state}
        aria-label={`AI model health: ${state}. ${tooltip}`}
        onMouseEnter={() => setShowTooltip(true)}
        onMouseLeave={() => setShowTooltip(false)}
        onFocus={() => setShowTooltip(true)}
        onBlur={() => setShowTooltip(false)}
        onClick={() => navigate('/settings/model-config')}
        className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg border border-slate-200 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-700 text-xs font-semibold text-slate-600 dark:text-slate-300 transition"
      >
        <span
          data-testid="model-health-dot"
          data-health={state}
          className={`h-2 w-2 rounded-full ${DOT_CLASSES[state]}`}
          aria-hidden="true"
        />
        <Brain className="h-3.5 w-3.5 text-slate-400" />
        <span className="max-w-[140px] truncate">{effectiveModel || 'No model configured'}</span>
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
