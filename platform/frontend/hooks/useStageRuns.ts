// SPDX-License-Identifier: MPL-2.0
/**
 * useStageRuns — tool-aware stage execution for the workspace panel (card T2).
 *
 * Generalizes useTofuStages WITHOUT duplicating it:
 *  - The opentofu track delegates to useTofuStages verbatim (REST source of
 *    truth, silent WS mirror degradation, delta upload, bounded repair loop).
 *  - CM tracks (ansible/chef/puppet) share the same gate/eligibility grammar
 *    via the generalized pure export `computeStageGates` (prerequisites[]),
 *    and dispatch through a thin `runCmStage` adapter against /api/cm.
 *
 * Honesty rules (hard):
 *  - Stages marked availability:'unavailable' are refused client-side; their
 *    availabilityNote is surfaced verbatim and they never transition to
 *    running/success (chef `test` until inspec lands in the sandbox image).
 *  - CM tracks execute LIVE (card T5) via POST /api/tofu/{sid}/cm/{stage}
 *    through the useCmStages transport module; execution outcomes travel in
 *    the response body (ok:false on failure) — honest state, never fake
 *    success. The server refuses chef `test` independently (structured 409).
 */
import { useCallback, useMemo, useRef, useState } from 'react';
import { renderFailure, useTofuStages } from './useTofuStages';
import type {
  PlanApprovalState,
  StageArtifacts,
  StageDiagnostic,
  StageGate,
  TofuStageLogEntry,
  TofuStageResult,
  TofuUiStageId,
  UseTofuStagesReturn,
} from './useTofuStages';
import { STAGE_PIPELINES, getPipeline, resolvePipeline } from '../constants/stagePipelines';
import type { StageDef, ToolId } from '../constants/stagePipelines';
import { localAuthService } from '../services/localAuthService';
import {
  CmStageTransportError,
  isCmStageUnavailable,
  requestCmStage,
} from './useCmStages';

export type ToolRunStatus = 'idle' | 'running' | 'success' | 'failed';

export interface ToolRunStage {
  id: string;
  status: ToolRunStatus;
  detail?: string;
  errorLog?: string;
  durationMs?: number;
  artifacts?: StageArtifacts;
}

export interface ToolRunState {
  stages: ToolRunStage[];
  eligibility: Record<string, StageGate>;
  running: ReadonlySet<string>;
  isExecuting: boolean;
  lastResults: Record<string, TofuStageResult>;
  diagnostics: Record<string, StageDiagnostic[]>;
}

export interface UseStageRunsOptions {
  sessionId?: string | null;
  /** Project CM election ('ansible'|'chef'|'puppet'|'none'|null|undefined). */
  cmTool?: string | null;
  /**
   * Active project (card T5): threaded into every CM stage request so the
   * server can settle bindings/run rows (they are project-scoped). Optional —
   * the session's workspace metadata may already name the project.
   */
  projectId?: string | null;
  /** Snapshot of editor buffers whose content is KNOWN (delegated to useTofuStages). */
  getFiles: () => Array<{ path: string; content: string }>;
  onLog?: (entry: TofuStageLogEntry) => void;
  /** Mirror autonomous-mode WS events (tofu track only). Default true. */
  wsMirror?: boolean;
  planApproval?: PlanApprovalState | null;
}

export interface UseStageRunsReturn {
  tracks: Record<ToolId, ToolRunState>;
  /** Any track currently executing. */
  isExecuting: boolean;
  /**
   * T8: resolves whether the stage PASSED (tofu delegates to useTofuStages'
   * boolean; CM already reported ok). Purely additive — existing `void`-style
   * callers ignore the value.
   */
  runStage: (tool: ToolId, stageId: string) => Promise<boolean>;
  runAll: (tool: ToolId) => Promise<void>;
  cancel: () => void;
  planApproval: PlanApprovalState | null;
  /**
   * Raw useTofuStages delegate — useTofuStages remains the executor for the
   * tofu track internally; panel internals (security outcome, repair loop,
   * simulated apply section …) keep consuming this unchanged.
   */
  tofu: UseTofuStagesReturn;
}

const CM_TOOLS: readonly ToolId[] = ['ansible', 'chef', 'puppet'];

const readAuthToken = (): string | null => {
  try {
    const token = localAuthService.getAuthToken();
    if (token) return token;
  } catch (err) {
    console.debug('[stage-runs] auth service lookup failed:', err);
  }
  try {
    return localStorage.getItem('iacgenie_token');
  } catch (err) {
    console.debug('[stage-runs] localStorage unavailable:', err);
    return null;
  }
};

const isAbortError = (err: unknown): boolean =>
  typeof err === 'object' && err !== null && (err as { name?: unknown }).name === 'AbortError';

// ---------------------------------------------------------------------------
// Pure gate computation — mirrors computeEligibility (useTofuStages :267–307)
// branch-for-branch, generalized to prerequisites[] + availability.
// ---------------------------------------------------------------------------

export function computeStageGates(
  pipeline: StageDef[],
  results: Partial<Record<string, 'success' | 'failed'>>,
  running: ReadonlySet<string>,
  hasSession: boolean,
  hasToken: boolean,
  planApproval?: PlanApprovalState | null
): Record<string, StageGate> {
  const gates: Record<string, StageGate> = {};
  const labelOf = (id: string): string =>
    pipeline.find((stage) => stage.id === id)?.label ?? id;
  const isUnavailable = (id: string): boolean =>
    pipeline.find((stage) => stage.id === id)?.availability === 'unavailable';

  for (const stage of pipeline) {
    if (!hasSession) {
      gates[stage.id] = { enabled: false, reason: 'No workspace session connected' };
      continue;
    }
    if (!hasToken) {
      gates[stage.id] = { enabled: false, reason: 'Sign in required' };
      continue;
    }
    if (running.has(stage.id)) {
      gates[stage.id] = { enabled: false, reason: 'Currently running' };
      continue;
    }
    // Unavailable stages are permanently locked with their verbatim note —
    // checked BEFORE prerequisites so the honest reason always wins.
    if (stage.availability === 'unavailable') {
      gates[stage.id] = {
        enabled: false,
        reason: stage.availabilityNote || `${stage.label} is unavailable.`,
      };
      continue;
    }
    // Prereq check skips stages marked unavailable (chef `test`).
    const activePrereqs = stage.prerequisites.filter((prereq) => !isUnavailable(prereq));
    const unmet = activePrereqs.filter((prereq) => results[prereq] !== 'success');
    if (unmet.length > 0) {
      gates[stage.id] = {
        enabled: false,
        reason: `Requires ${unmet.map(labelOf).join(', ')} to succeed first`,
      };
      continue;
    }
    // VFY-2.3 human gate (tofu track): Apply stays locked until the plan is approved.
    if (stage.requiresApproval && planApproval) {
      if (!planApproval.hasPlan) {
        gates[stage.id] = { enabled: false, reason: 'Run Plan to produce a reviewable plan' };
        continue;
      }
      if (!planApproval.approved) {
        gates[stage.id] = { enabled: false, reason: 'Approve the plan before applying' };
        continue;
      }
    }
    gates[stage.id] = { enabled: true };
  }
  return gates;
}

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

interface CmTrackRuntime {
  statuses: Record<string, ToolRunStatus>;
  errorLogs: Record<string, string | undefined>;
  results: Partial<Record<string, 'success' | 'failed'>>;
  lastResults: Record<string, TofuStageResult>;
  durations: Record<string, number | undefined>;
}

const emptyCmRuntime = (): CmTrackRuntime => ({
  statuses: {},
  errorLogs: {},
  results: {},
  lastResults: {},
  durations: {},
});

export function useStageRuns(options: UseStageRunsOptions): UseStageRunsReturn {
  const { sessionId = null, cmTool = null, wsMirror = true } = options;

  // The tofu track executor — verbatim delegation.
  const tofu = useTofuStages({
    sessionId,
    getFiles: options.getFiles,
    onLog: options.onLog,
    wsMirror,
    planApproval: options.planApproval,
  });

  const activeTools = useMemo<ToolId[]>(
    () => resolvePipeline(cmTool).map((track) => track.tool),
    [cmTool]
  );

  // CM track runtime state. Refs hold synchronous truth (safe inside async
  // callbacks); state snapshots drive re-renders.
  const [cmSnapshot, setCmSnapshot] = useState<Partial<Record<ToolId, CmTrackRuntime>>>({});
  const cmRef = useRef<Partial<Record<ToolId, CmTrackRuntime>>>({});
  const cmRunningRef = useRef<Partial<Record<ToolId, Set<string>>>>({});
  const cmControllersRef = useRef<Map<string, AbortController>>(new Map());
  const cmCancelRef = useRef(false);
  const mountedRef = useRef(true);

  const optionsRef = useRef(options);
  optionsRef.current = options;

  const token = readAuthToken();
  const hasSession = Boolean(sessionId);
  const hasToken = Boolean(token);

  const emitLog = useCallback((entry: TofuStageLogEntry) => {
    const sink = optionsRef.current.onLog;
    if (!sink) return;
    try {
      sink(entry);
    } catch (err) {
      console.debug('[stage-runs] log sink threw:', err);
    }
  }, []);

  const runtimeFor = useCallback((tool: ToolId): CmTrackRuntime => {
    if (!cmRef.current[tool]) cmRef.current[tool] = emptyCmRuntime();
    return cmRef.current[tool]!;
  }, []);

  const publishCm = useCallback(() => {
    if (!mountedRef.current) return;
    setCmSnapshot({ ...cmRef.current });
  }, []);

  const patchCmStage = useCallback(
    (tool: ToolId, stageId: string, status: ToolRunStatus, errorLog?: string) => {
      const runtime = runtimeFor(tool);
      runtime.statuses = { ...runtime.statuses, [stageId]: status };
      runtime.errorLogs = { ...runtime.errorLogs, [stageId]: errorLog };
      publishCm();
    },
    [publishCm, runtimeFor]
  );

  /** Thin CM adapter — POSTs to /api/tofu/{sid}/cm/{stage} via the useCmStages
   *  transport module (card T5). Any non-2xx (structured refusals: chef test's
   *  cli_unavailable:inspec 409, sandbox-policy 409s, ...) is surfaced VERBATIM
   *  as the stage's failure reason. Execution outcomes travel in the body
   *  (ok:false on failure). Never fabricates success. */
  const runCmStage = useCallback(
    async (tool: ToolId, stageId: string): Promise<boolean> => {
      const def = getPipeline(tool).find((stage) => stage.id === stageId);
      if (!def || def.runner !== 'cm') return false;

      // Hard refusal: unavailable stages never touch the network, never run.
      if (isCmStageUnavailable(def)) {
        emitLog({
          stage: `cm_${stageId}`,
          status: 'info',
          message: def.availabilityNote || `${def.label} is unavailable.`,
        });
        return false;
      }

      const sid = optionsRef.current.sessionId ?? null;
      const authToken = readAuthToken();
      if (!sid || !authToken) {
        emitLog({
          stage: `cm_${stageId}`,
          status: 'error',
          message: 'No workspace session connected — cannot run CM stages.',
        });
        return false;
      }
      const running = cmRunningRef.current[tool] ?? new Set<string>();
      if (running.has(stageId)) return false;

      const runtime = runtimeFor(tool);
      const gate = computeStageGates(getPipeline(tool), runtime.results, running, true, true, null)[
        stageId
      ];
      if (!gate || !gate.enabled) {
        emitLog({
          stage: `cm_${stageId}`,
          status: 'info',
          message: gate?.reason || `${def.label} is not runnable right now.`,
        });
        return false;
      }

      if (!cmRunningRef.current[tool]) cmRunningRef.current[tool] = new Set<string>();
      cmRunningRef.current[tool]!.add(stageId);
      publishCm();
      patchCmStage(tool, stageId, 'running');
      emitLog({ stage: `cm_${stageId}`, status: 'running', message: `Running ${def.cmd} …` });

      const backend = def.backendStage ?? def.id;
      const controller = new AbortController();
      cmControllersRef.current.set(`${tool}:${stageId}`, controller);

      let ok = false;
      try {
        // requestCmStage: the single fetch (bearer auth, abort-aware). Throws
        // CmStageTransportError on non-2xx (server reason verbatim) and on an
        // unparsable 2xx body (HTTP-status message).
        const body = await requestCmStage({
          sid,
          stage: backend,
          tool,
          projectId: optionsRef.current.projectId ?? null,
          authToken,
          signal: controller.signal,
        });
        runtime.lastResults = { ...runtime.lastResults, [stageId]: body };
        runtime.durations = { ...runtime.durations, [stageId]: body.duration_ms };
        if (body.ok === true) {
          runtime.results = { ...runtime.results, [stageId]: 'success' };
          patchCmStage(tool, stageId, 'success');
          emitLog({ stage: `cm_${stageId}`, status: 'success', message: `cm ${backend} finished (exit ${body.exit_code ?? 'n/a'}, ${body.duration_ms ?? 'unknown'} ms)` });
          ok = true;
        } else {
          runtime.results = { ...runtime.results, [stageId]: 'failed' };
          const failure = renderFailure(body, backend);
          patchCmStage(tool, stageId, 'failed', failure);
          emitLog({ stage: `cm_${stageId}`, status: 'error', message: failure.split('\n')[0] });
        }
      } catch (err) {
        if (isAbortError(err)) {
          patchCmStage(tool, stageId, 'idle');
          emitLog({ stage: `cm_${stageId}`, status: 'info', message: 'Run cancelled.' });
        } else if (err instanceof CmStageTransportError) {
          // Structured refusal / transport failure: server reason verbatim.
          runtime.results = { ...runtime.results, [stageId]: 'failed' };
          patchCmStage(tool, stageId, 'failed', err.message);
          emitLog({ stage: `cm_${stageId}`, status: 'error', message: err.message });
        } else {
          const reason = err instanceof Error ? err.message : String(err);
          runtime.results = { ...runtime.results, [stageId]: 'failed' };
          patchCmStage(tool, stageId, 'failed', `Network error: ${reason}`);
          emitLog({ stage: `cm_${stageId}`, status: 'error', message: `Network error: ${reason}` });
        }
      } finally {
        cmControllersRef.current.delete(`${tool}:${stageId}`);
        cmRunningRef.current[tool]?.delete(stageId);
        publishCm();
      }

      return ok;
    },
    [emitLog, patchCmStage, publishCm, runtimeFor]
  );

  const runStage = useCallback(
    async (tool: ToolId, stageId: string): Promise<boolean> => {
      const def = getPipeline(tool).find((stage) => stage.id === stageId);
      if (!def) return false;
      if (def.runner === 'tofu') {
        // T8: surface the resolved ok (same boolean codeActionBridgeRef.runFormat
        // already consumes) so the stage-fix accept handler can observe it.
        return await tofu.runStage(stageId as TofuUiStageId);
      }
      return await runCmStage(tool, stageId);
    },
    [runCmStage, tofu]
  );

  const runAll = useCallback(
    async (tool: ToolId): Promise<void> => {
      if (tool === 'opentofu') {
        await tofu.runAll();
        return;
      }
      cmCancelRef.current = false;
      let stoppedAt: string | null = null;
      for (const stage of getPipeline(tool)) {
        if (cmCancelRef.current) {
          stoppedAt = stage.id;
          break;
        }
        // Unavailable stages are skipped by the chain — never a fake success.
        if (stage.availability === 'unavailable') continue;
        const ok = await runCmStage(tool, stage.id);
        if (!ok) {
          stoppedAt = stage.id;
          break;
        }
      }
      const finished = stoppedAt === null;
      emitLog({
        stage: `${tool}_pipeline`,
        status: finished ? 'success' : 'error',
        message: finished
          ? 'Pipeline finished — all executed stages succeeded.'
          : `Pipeline stopped at ${
              stoppedAt ? getPipeline(tool).find((s) => s.id === stoppedAt)?.label ?? stoppedAt : 'unknown stage'
            }.`,
      });
    },
    [emitLog, runCmStage, tofu]
  );

  const cancel = useCallback(() => {
    tofu.cancel();
    cmCancelRef.current = true;
    cmControllersRef.current.forEach((controller, key) => {
      try {
        controller.abort();
      } catch (err) {
        console.debug('[stage-runs] abort failed:', err);
      }
      const [tool, stageId] = key.split(':') as [ToolId, string];
      patchCmStage(tool, stageId, 'idle');
    });
    cmControllersRef.current.clear();
  }, [patchCmStage, tofu]);

  // -------------------------------------------------------------------------
  // Track assembly
  // -------------------------------------------------------------------------

  const buildTofuTrack = useCallback((): ToolRunState => {
    const running = new Set<string>(
      tofu.stages.filter((stage) => stage.status === 'running').map((stage) => stage.id)
    );
    const stages: ToolRunStage[] = tofu.stages.map((stage) => {
      const result = tofu.lastResults[stage.id as TofuUiStageId];
      return {
        id: stage.id,
        status: stage.status,
        errorLog: stage.errorLog,
        durationMs: result?.duration_ms,
        artifacts: result?.artifacts,
      };
    });
    const diagnostics: Record<string, StageDiagnostic[]> = {};
    if (tofu.diagnostics.length > 0) {
      for (const stage of tofu.stages) {
        if (stage.status === 'failed') diagnostics[stage.id] = tofu.diagnostics;
      }
    }
    return {
      stages,
      eligibility: tofu.eligibility,
      running,
      isExecuting: tofu.isExecuting,
      lastResults: { ...tofu.lastResults },
      diagnostics,
    };
  }, [tofu]);

  const buildCmTrack = useCallback(
    (tool: ToolId): ToolRunState => {
      const pipeline = getPipeline(tool);
      const active = activeTools.includes(tool);
      const runtime = runtimeFor(tool);
      const running = cmRunningRef.current[tool] ?? new Set<string>();

      const stages: ToolRunStage[] = pipeline.map((def) => ({
        id: def.id,
        status: runtime.statuses[def.id] ?? 'idle',
        errorLog: runtime.errorLogs[def.id],
        durationMs: runtime.durations[def.id],
        artifacts: runtime.lastResults[def.id]?.artifacts,
      }));

      const eligibility: Record<string, StageGate> = active
        ? computeStageGates(pipeline, runtime.results, running, hasSession, hasToken, null)
        : Object.fromEntries(
            pipeline.map((def) => [
              def.id,
              { enabled: false, reason: `${tool} is not elected for this project` },
            ])
          );

      const anyRunning = running.size > 0;
      return {
        stages,
        eligibility,
        running,
        isExecuting: anyRunning,
        lastResults: { ...runtime.lastResults },
        diagnostics: {},
      };
    },
    [activeTools, hasSession, hasToken, runtimeFor]
  );

  const tracks = useMemo<Record<ToolId, ToolRunState>>(() => {
    return {
      opentofu: buildTofuTrack(),
      ansible: buildCmTrack('ansible'),
      chef: buildCmTrack('chef'),
      puppet: buildCmTrack('puppet'),
    };
  }, [buildCmTrack, buildTofuTrack, cmSnapshot]);

  const isExecuting =
    tofu.isExecuting || CM_TOOLS.some((tool) => (cmRunningRef.current[tool]?.size ?? 0) > 0);

  return {
    tracks,
    isExecuting,
    runStage,
    runAll,
    cancel,
    planApproval: options.planApproval ?? null,
    tofu,
  };
}

// Re-exported for consumers that only import from useStageRuns.
export { STAGE_PIPELINES };

export default useStageRuns;
