// SPDX-License-Identifier: MPL-2.0
/**
 * T1 (pure derivation core) — the sketch's JS logic (trackState, dirBadge,
 * prereqsMet, missingPrereqs, directory model from
 * ~/iacgenie-ui-sketches/13-directory-scoped/index.html) as tested PURE
 * TypeScript over the EXISTING catalog (constants/stagePipelines.ts).
 * No React, no duplication of stage data.
 */
import type { GeneratedFile } from '../../types';
import type { StageDef, ToolId } from '../../constants/stagePipelines';
import { resolvePipeline } from '../../constants/stagePipelines';
import { classifyFileToLane, LANE_ORDER } from './laneClassification';
import { CROSS_TRACK_PREREQS } from '../../constants/trackHandoffs';

/**
 * Same union as Runbar's RunbarScanStatus (ui/ide/Runbar.tsx) — T5 repoints
 * GeneratorUI at this export, T6 deletes Runbar. Duplicated (not imported) so
 * this module stays dependency-free of the component it will replace.
 */
export type ScanStatus = 'idle' | 'running' | 'pass' | 'fail' | 'off';

/** Canonical project directory per track (sketch: 'tofu/', 'ansible/', ...). */
export const DIR_FOR_TRACK: Record<ToolId, string> = {
  opentofu: 'tofu/',
  ansible: 'ansible/',
  chef: 'chef/',
  puppet: 'puppet/',
};

const DIR_OTHER = 'other/';

/** One generated directory and the pipeline track (if any) it belongs to. */
export interface DirectoryModel {
  dir: string;
  track: ToolId | null;
  files: GeneratedFile[];
}

export type TrackState =
  | { kind: 'done' }
  | { kind: 'running'; stage: StageDef }
  | { kind: 'action'; stage: StageDef; gate: boolean }
  | { kind: 'waiting'; stage: StageDef; missing: string[] };

export type DirBadge = { cls: 'ready' | 'gate' | 'done' | 'wait'; txt: string };

/** Per-stage run state as projected by the panel (MonacoWorkspacePanel RunbarState). */
export type TrackStatesByStage = Record<string, Record<string, { status: string; running?: boolean }>>;

/** Cross-track handoff table shape (constants/trackHandoffs.ts). */
export type HandoffTable = Record<string, Array<{ tool: ToolId; stageId: string }>>;

const TRACK_BY_DIR_SEGMENT: Record<string, ToolId> = {
  tofu: 'opentofu',
  opentofu: 'opentofu',
  ansible: 'ansible',
  chef: 'chef',
  puppet: 'puppet',
};

/**
 * Rules §3.4 — directories come FROM the generated code, one track per dir.
 *
 * Rule 1 (prefix grouping): a file whose name carries a path prefix
 * ('tofu/main.tf') groups under its FIRST segment; known track segments map
 * to their track, everything else ('other/...') to track null.
 *
 * Rule 2 (lane synthesis — PRIMARY production path per supervisor Q2: real
 * sandbox generations use FLAT names like main.tf/versions.tf): flat files
 * are synthesized into canonical track dirs via the FileTree lane
 * classifier. Unmatched files land in 'other/' with track null.
 *
 * Deterministic ordering: known tracks first (LANE_ORDER), then 'other/',
 * then any remaining prefixed dirs in first-appearance order.
 */
export function deriveDirectoryModel(files: GeneratedFile[], cmTool: string | null): DirectoryModel[] {
  const normalizedCmTool = cmTool && cmTool !== 'none' ? cmTool.toLowerCase() : null;
  const byDir = new Map<string, { track: ToolId | null; files: GeneratedFile[] }>();

  for (const file of files) {
    let dir: string;
    let track: ToolId | null;
    const slash = file.name.indexOf('/');
    if (slash > 0) {
      // Rule 1 — prefix grouping (secondary path).
      const seg = file.name.slice(0, slash);
      dir = `${seg}/`;
      track = TRACK_BY_DIR_SEGMENT[seg] ?? null;
    } else {
      // Rule 2 — flat-name lane synthesis (primary production path).
      const lane = classifyFileToLane(file, normalizedCmTool);
      dir = lane === 'other' ? DIR_OTHER : DIR_FOR_TRACK[lane];
      track = lane === 'other' ? null : lane;
    }
    const existing = byDir.get(dir);
    if (existing) {
      existing.files.push(file);
    } else {
      byDir.set(dir, { track, files: [file] });
    }
  }

  const rankByDir: Record<string, number> = {};
  LANE_ORDER.forEach((lane, i) => {
    // LANE_ORDER carries only ToolIds (never 'other'), but the LaneId type
    // admits it — narrow so the Record<ToolId, string> index is safe.
    if (lane === 'other') return;
    rankByDir[DIR_FOR_TRACK[lane]] = i;
  });
  const rank = (dir: string): number => {
    if (dir in rankByDir) return rankByDir[dir];
    return dir === DIR_OTHER ? LANE_ORDER.length : LANE_ORDER.length + 1;
  };

  return Array.from(byDir.entries())
    .map(([dir, entry]) => ({ dir, track: entry.track, files: entry.files }))
    .sort((a, b) => rank(a.dir) - rank(b.dir));
}

/**
 * Mirrors sketch 13 `trackState()`:
 *  - done    = every RUNNABLE stage of the track succeeded (stages flagged
 *              availability:'unavailable' — e.g. chef Test — never block done)
 *  - running = any stage of this tool is marked running in tracksState
 *  - else    = first non-done runnable stage; its prerequisites are the
 *              catalog `prerequisites` (intra-track) PLUS the
 *              CROSS_TRACK_PREREQS entries for '<tool>:<stageId>'.
 * `missing` renders cross-track entries dir-prefixed ('tofu/ apply'),
 * intra-track entries bare ('format').
 */
export function deriveTrackState(
  tool: ToolId,
  stages: StageDef[],
  tracksState: TrackStatesByStage,
  handoffs: HandoffTable = CROSS_TRACK_PREREQS
): TrackState {
  const toolStates = tracksState[tool] ?? {};
  const succeeded = (id: string): boolean => toolStates[id]?.status === 'success';

  const runnable = stages.filter((s) => s.availability !== 'unavailable');
  if (runnable.every((s) => succeeded(s.id))) return { kind: 'done' };

  for (const stage of stages) {
    const st = toolStates[stage.id];
    if (st && (st.running === true || st.status === 'running')) {
      return { kind: 'running', stage };
    }
  }

  const next = runnable.find((s) => !succeeded(s.id));
  if (!next) return { kind: 'done' }; // defensive — unreachable when runnable is non-empty

  const missing: string[] = [];
  for (const pre of next.prerequisites) {
    if (!succeeded(pre)) missing.push(pre);
  }
  for (const h of handoffs[`${tool}:${next.id}`] ?? []) {
    if (tracksState[h.tool]?.[h.stageId]?.status !== 'success') {
      missing.push(`${DIR_FOR_TRACK[h.tool]} ${h.stageId}`);
    }
  }
  if (missing.length > 0) return { kind: 'waiting', stage: next, missing };

  return { kind: 'action', stage: next, gate: next.requiresApproval === true };
}

/** Badge for a directory = condensed state of its track (sketch `dirBadge()`). */
export function deriveDirBadge(state: TrackState): DirBadge {
  switch (state.kind) {
    case 'done':
      return { cls: 'done', txt: 'done' };
    case 'running':
      return { cls: 'ready', txt: 'running' };
    case 'waiting':
      return { cls: 'wait', txt: 'waiting' };
    case 'action':
      return state.gate ? { cls: 'gate', txt: 'approve' } : { cls: 'ready', txt: 'ready' };
  }
}

/**
 * Which track owns a stage id — infra-first-wins over resolvePipeline(cmTool),
 * the same rule as the panel's RunbarState projection (MonacoWorkspacePanel.tsx:
 * "First track wins on shared ids — the infra track precedes CM tracks").
 */
export function attributeStageToTrack(stageId: string, cmTool: string | null): ToolId | null {
  for (const { tool, stages } of resolvePipeline(cmTool)) {
    if (stages.some((s) => s.id === stageId)) return tool;
  }
  return null;
}
