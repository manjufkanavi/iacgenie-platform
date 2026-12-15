// SPDX-License-Identifier: MPL-2.0
import React from 'react';
import { Cpu, Loader2, Circle, CheckCircle2, XCircle, HelpCircle } from 'lucide-react';

export interface GeneratingStage {
  label: string;
  state: 'pending' | 'active' | 'completed' | 'failed' | 'needs_input';
  durationMs?: number;
}

export interface GeneratingPlaceholderProps {
  stages: GeneratingStage[];
  elapsedMs: number;
}

const formatElapsed = (ms: number): string => {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}:${String(seconds).padStart(2, '0')}`;
};

const formatDuration = (ms?: number): string | null => {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms <= 0) return null;
  return `${Math.round(ms / 1000)}s`;
};

const StageIcon: React.FC<{ state: GeneratingStage['state'] }> = ({ state }) => {
  switch (state) {
    case 'active':
      return <Loader2 size={16} className="text-brand-primary animate-spin shrink-0" />;
    case 'completed':
      return <CheckCircle2 size={16} className="text-emerald-500 shrink-0" />;
    case 'failed':
      return <XCircle size={16} className="text-red-500 shrink-0" />;
    case 'needs_input':
      return <HelpCircle size={16} className="text-amber-500 shrink-0" />;
    default:
      return <Circle size={16} className="text-slate-300 dark:text-slate-600 shrink-0" />;
  }
};

/**
 * Honest generation placeholder — replaces the old fake 0→85%-over-45s bar.
 * Shows REAL phase completions (fed by the same `railPhaseStates` data as the
 * PipelineRail) plus a live elapsed timer. No invented percentages.
 */
const GeneratingPlaceholder: React.FC<GeneratingPlaceholderProps> = ({ stages, elapsedMs }) => (
  <div className="max-w-xl w-full flex flex-col items-center">
    <div className="relative mb-2">
      <div className="w-12 h-12 rounded-xl bg-orange-100 dark:bg-orange-950/40 flex items-center justify-center">
        <Cpu size={22} className="text-brand-primary" />
      </div>
      <div className="absolute -bottom-1 -right-1 w-5 h-5 rounded-full bg-white dark:bg-gray-900 border-2 border-white dark:border-gray-900 flex items-center justify-center">
        <Loader2 size={12} className="text-brand-primary animate-spin" />
      </div>
    </div>

    <h3 className="text-xl font-bold text-slate-900 dark:text-white mt-4">
      Generating Infrastructure Code
    </h3>
    <p className="text-sm font-normal text-slate-500 max-w-md text-center mt-2">
      Our AI agents are planning and synthesizing your infrastructure. This usually takes 30–60 seconds.
    </p>

    <p className="mt-3 text-[13px] font-mono text-slate-500 tabular-nums" role="status" aria-live="polite">
      Elapsed {formatElapsed(elapsedMs)}
    </p>

    {stages.length > 0 && (
      <ol className="w-full max-w-sm mx-auto mt-6 space-y-1.5">
        {stages.map((stage, idx) => {
          const duration = stage.state === 'completed' ? formatDuration(stage.durationMs) : null;
          return (
            <li
              key={`${stage.label}-${idx}`}
              aria-current={stage.state === 'active' ? 'step' : undefined}
              className={`flex items-center gap-2.5 rounded-lg px-3 py-2 ${
                stage.state === 'active' ? 'bg-orange-100/60 dark:bg-orange-950/30' : ''
              }`}
            >
              <StageIcon state={stage.state} />
              <span
                className={`text-[13px] font-medium flex-1 ${
                  stage.state === 'active'
                    ? 'text-slate-900 dark:text-white'
                    : stage.state === 'completed'
                      ? 'text-slate-600 dark:text-slate-400'
                      : 'text-slate-400'
                }`}
              >
                {stage.label}
              </span>
              {duration && (
                <span className="text-xs font-mono text-slate-400 tabular-nums">{duration}</span>
              )}
            </li>
          );
        })}
      </ol>
    )}
  </div>
);

export default GeneratingPlaceholder;
