// SPDX-License-Identifier: MPL-2.0
import React, { useMemo } from 'react';
import { motion } from 'framer-motion';
import { Check, X, HelpCircle, Circle, Loader2 } from 'lucide-react';
import { PipelinePhase } from '../types';

export type RailPhaseState = 'pending' | 'active' | 'completed' | 'failed' | 'needs_input';

export interface PipelineRailProps {
  phases: PipelinePhase[];
  currentPhase: PipelinePhase | null;
  phaseStates: Record<string, RailPhaseState>;
  /**
   * P2.2 (opt-in): dual-track lanes for composite runs. When present AND the
   * pipeline actually carries `configure`/`verify`, the rail splits into two
   * labelled lanes (Provisioning / Configuration). Absent prop OR no CM phases
   * → today's single-lane DOM, untouched.
   */
  tracks?: { provisioningLabel: string; configurationLabel: string };
}

interface GroupedStage {
  id: string;
  label: string;
  phases: PipelinePhase[];
  /**
   * F1.5: drawn ONLY when one of its phases is actually in the pipeline. The
   * configuration-management groups qualify - a project that picked no tool
   * never carries `configure`/`verify`, and its rail must look EXACTLY as it
   * did before those phases existed.
   */
  optional?: boolean;
}

const STAGES: GroupedStage[] = [
  { id: 'prep', label: 'Preparation', phases: ['clarify', 'init'] },
  { id: 'gen', label: 'Generation', phases: ['generate', 'format'] },
  { id: 'val', label: 'Validation', phases: ['static_analysis', 'validate'] },
  { id: 'rev', label: 'Review', phases: ['plan_review', 'plan', 'apply_review'] },
  { id: 'dep', label: 'Deployment', phases: ['apply', 'complete', 'escalate'] },
  // F1.5 — configuration management. Ordered AFTER deployment because a
  // converging/verifying run happens once the infrastructure exists.
  { id: 'cfg', label: 'Configuration', phases: ['configure'], optional: true },
  { id: 'vfy', label: 'Verification', phases: ['verify'], optional: true },
];

const PipelineRail: React.FC<PipelineRailProps> = ({
  phases: incomingPhases,
  currentPhase,
  phaseStates: incomingPhaseStates,
  tracks,
}) => {
  // Defensive: callers may hand over undefined collections while a session's store
  // slices are still hydrating — fall back to empties instead of throwing.
  const phases = Array.isArray(incomingPhases) ? incomingPhases : [];
  const phaseStates = (incomingPhaseStates && typeof incomingPhaseStates === 'object'
    ? incomingPhaseStates
    : {}) as Record<string, RailPhaseState>;
  // Determine the state of each grouped stage based on its constituent phases
  const stageStates = useMemo(() => {
    return STAGES.map((stage) => {
      let state: RailPhaseState = 'pending';
      let hasFailed = false;
      let hasNeedsInput = false;
      let isActive = false;
      let allCompleted = true;
      let anyStarted = false;

      for (const phase of stage.phases) {
        // If the phase is not even in the pipeline, we skip it
        if (!phases.includes(phase)) continue;

        const pState = phaseStates[phase] || 'pending';
        if (pState === 'failed') hasFailed = true;
        if (pState === 'needs_input') hasNeedsInput = true;
        if (pState === 'active' || phase === currentPhase) isActive = true;
        if (pState !== 'completed') allCompleted = false;
        if (pState !== 'pending') anyStarted = true;
      }

      if (hasFailed) state = 'failed';
      else if (hasNeedsInput) state = 'needs_input';
      else if (isActive) state = 'active';
      else if (allCompleted && anyStarted) state = 'completed';
      else if (anyStarted) state = 'active'; // Partway through

      return { ...stage, state };
    });
  }, [phases, currentPhase, phaseStates]);

  // Groups marked `optional` only earn a slot when the pipeline really has one
  // of their phases; every other group is unconditional (byte-identical rails
  // for non-CM projects).
  const visibleStages = useMemo(
    () =>
      stageStates.filter(
        (stage) => !stage.optional || stage.phases.some((phase) => phases.includes(phase)),
      ),
    [stageStates, phases],
  );

  // Find index of the highest active or completed stage to fill the progress bar
  const activeIndex = visibleStages.reduce((acc, stage, idx) => {
    if (stage.state !== 'pending') return idx;
    return acc;
  }, -1);

  const progressPercentage =
    activeIndex >= 0 && visibleStages.length > 1
      ? (activeIndex / (visibleStages.length - 1)) * 100
      : 0;

  // One stage node — markup shared verbatim between the single-lane and the
  // dual-lane renders so per-group icons/colors/labels never drift.
  type VisibleStage = (typeof visibleStages)[number];
  const renderStageNode = (stage: VisibleStage, idx: number, laneActiveIndex: number) => {
          const isPast = idx < laneActiveIndex;
          const isCurrent = idx === laneActiveIndex;

          let Icon = Circle;
          let iconClass = 'text-slate-300 dark:text-slate-600';
          let bgClass = 'bg-white dark:bg-[#0d1117] border-2 border-slate-200 dark:border-slate-800';
          let ringClass = '';
          if (stage.state === 'completed' || isPast) {
            Icon = Check;
            iconClass = 'text-white';
            bgClass = 'bg-emerald-500 border-2 border-emerald-500';
          } else if (stage.state === 'active') {
            Icon = Loader2;
            iconClass = 'text-[#f97316] animate-spin';
            bgClass = 'bg-white dark:bg-[#0d1117] border-2 border-[#f97316]';
            ringClass = 'ring-4 ring-[#f97316]/20';
          } else if (stage.state === 'needs_input') {
            Icon = HelpCircle;
            iconClass = 'text-amber-500';
            bgClass = 'bg-white dark:bg-[#0d1117] border-2 border-amber-500';
            ringClass = 'ring-4 ring-amber-500/20 animate-pulse';
          } else if (stage.state === 'failed') {
            Icon = X;
            iconClass = 'text-white';
            bgClass = 'bg-red-500 border-2 border-red-500';
            ringClass = 'ring-4 ring-red-500/20';
          }

          return (
            <li
              key={stage.id}
              aria-current={isCurrent ? 'step' : undefined}
              className="flex flex-col items-center gap-1.5 list-none"
            >
              <motion.div
                layout
                initial={{ scale: 0.8, opacity: 0 }}
                animate={{ scale: 1, opacity: 1 }}
                transition={{ delay: idx * 0.1 }}
                title={`${stage.label}: ${stage.state}`}
                className={`w-8 h-8 rounded-full flex items-center justify-center z-10 transition-all duration-300 ${bgClass} ${ringClass}`}
              >
                <Icon size={14} className={iconClass} strokeWidth={3} />
              </motion.div>

              <span
                className={`text-xs font-semibold whitespace-nowrap transition-colors duration-300 text-center ${
                  isCurrent ? 'hidden sm:block text-[#ea580c] dark:text-[#fb923c] font-semibold' :
                  (isPast || stage.state === 'completed') ? 'hidden sm:block text-slate-700 dark:text-slate-300' :
                  'hidden sm:block text-slate-400 dark:text-slate-600'
                }`}
              >
                {stage.label}
              </span>
            </li>
          );
  };

  // P2.2 dual-track split: only when tracks were supplied AND the pipeline
  // really entered a CM phase; otherwise the single-lane path below is exact.
  const hasCmPhases = phases.includes('configure') || phases.includes('verify');
  const dualTrack = Boolean(tracks) && hasCmPhases;

  if (dualTrack && tracks) {
    const laneStages = (stages: VisibleStage[]) => {
      const laneActive = stages.reduce((acc, stage, idx) => {
        if (stage.state !== 'pending') return idx;
        return acc;
      }, -1);
      const laneProgress =
        laneActive >= 0 && stages.length > 1 ? (laneActive / (stages.length - 1)) * 100 : 0;
      return { laneActive, laneProgress };
    };

    const provStages = visibleStages.filter((stage) => !stage.optional);
    const cfgStages = visibleStages.filter((stage) => stage.optional);
    const prov = laneStages(provStages);
    const cfg = laneStages(cfgStages);

    const renderLane = (
      laneKey: 'provisioning' | 'configuration',
      label: string,
      stages: VisibleStage[],
      metrics: { laneActive: number; laneProgress: number }
    ) => (
      <section aria-label={label} className="w-full">
        <p
          data-testid={`rail-track-${laneKey}`}
          className="text-xs font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400 mb-2 text-center"
        >
          {label}
        </p>
        <ol aria-label={`Pipeline stages — ${label}`} className="relative flex justify-between items-start w-full">
          {/* Background Track — aligned with the node row (nodes are h-8). */}
          <li aria-hidden="true" className="absolute top-4 left-0 w-full h-1 -translate-y-1/2 bg-slate-200 dark:bg-slate-800 rounded-full overflow-hidden list-none" />
          {/* Active Progress Track */}
          <motion.li
            aria-hidden="true"
            className="absolute top-4 left-0 h-1 -translate-y-1/2 bg-[#f97316] rounded-full list-none"
            initial={{ width: 0 }}
            animate={{ width: `${metrics.laneProgress}%` }}
            transition={{ duration: 0.5, ease: "easeInOut" }}
          />
          {stages.map((stage, idx) => renderStageNode(stage, idx, metrics.laneActive))}
        </ol>
      </section>
    );

    return (
      <div className="w-full max-w-4xl mx-auto py-8 space-y-10">
        {renderLane('provisioning', tracks.provisioningLabel, provStages, prov)}
        {cfgStages.length > 0 && renderLane('configuration', tracks.configurationLabel, cfgStages, cfg)}
      </div>
    );
  }

  return (
    <div className="w-full max-w-4xl mx-auto py-8">
      <ol aria-label="Pipeline stages" className="relative flex justify-between items-start w-full">
        {/* Background Track — aligned with the node row (nodes are h-8). */}
        <li aria-hidden="true" className="absolute top-4 left-0 w-full h-1 -translate-y-1/2 bg-slate-200 dark:bg-slate-800 rounded-full overflow-hidden list-none" />

        {/* Active Progress Track */}
        <motion.li
          aria-hidden="true"
          className="absolute top-4 left-0 h-1 -translate-y-1/2 bg-[#f97316] rounded-full list-none"
          initial={{ width: 0 }}
          animate={{ width: `${progressPercentage}%` }}
          transition={{ duration: 0.5, ease: "easeInOut" }}
        />

        {visibleStages.map((stage, idx) => renderStageNode(stage, idx, activeIndex))}
      </ol>
    </div>
  );
};

export default PipelineRail;
