// SPDX-License-Identifier: MPL-2.0
/**
 * T1 (pure derivation core) — additive CROSS-track prerequisites (card T1, Q1).
 *
 * The declarative catalog (constants/stagePipelines.ts) stays UNTOUCHED and
 * remains the single source of truth for intra-track `prerequisites`; this
 * file only ADDS cross-track handoff edges the pure track model needs
 * (e.g. ansible deploy cannot run until the infra track has applied).
 *
 * Keyed "<tool>:<stageId>" — the stage whose gate is widened. stagePipelines.test.ts
 * still pins prereq validity for the catalog; keys here must reference stage
 * ids that exist in STAGE_PIPELINES.
 */
import type { ToolId } from './stagePipelines';

export const CROSS_TRACK_PREREQS: Record<string, Array<{ tool: ToolId; stageId: string }>> = {
  'ansible:deploy': [{ tool: 'opentofu', stageId: 'apply' }],
};
