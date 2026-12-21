// SPDX-License-Identifier: MPL-2.0
/**
 * useCmStages — CM stage transport module (card T5).
 *
 * The CONFIGURE-MANAGEMENT tracks (ansible/chef/puppet from
 * constants/stagePipelines.ts) execute through ONE session-scoped endpoint:
 *
 *   POST /api/tofu/{session_id}/cm/{stage}
 *
 * This module is PURE TRANSPORT + the client refusal predicate — deliberately
 * NOT a hook: useStageRuns keeps ownership of AbortControllers, the per-stage
 * running-set lock and the gate computation, so wiring the adapter changed as
 * little as possible (same conventions as useTofuStages: REST source of
 * truth, bearer auth, abort-on-cancel, silent degradation).
 *
 * Honesty rules (hard):
 *  - `isCmStageUnavailable` refuses stages marked availability:'unavailable'
 *    (chef `test` while the pinned image ships inspec as a library only).
 *    Their availabilityNote is surfaced VERBATIM and they never touch the
 *    network — the server answers an independent structured 409 anyway.
 *  - A non-2xx answer is described by the shared `describeTransportError`
 *    (server reason verbatim); nothing here invents success or failure.
 */
import { API_BASE } from '../apiBase';
import type { StageDef } from '../constants/stagePipelines';
import { describeTransportError } from './useTofuStages';
import type { TofuStageResult } from './useTofuStages';

/** Endpoint for one CM stage of one workspace session. */
export function CM_STAGE_ENDPOINT(sid: string, stage: string): string {
  return `${API_BASE}/api/tofu/${encodeURIComponent(sid)}/cm/${encodeURIComponent(stage)}`;
}

/** Client-side refusal predicate — byte-identical to the catalog check
 *  useStageRuns has always applied (availability === 'unavailable'). */
export function isCmStageUnavailable(
  def: Pick<StageDef, 'availability'>
): boolean {
  return def.availability === 'unavailable';
}

export interface CmStageRequestOptions {
  /** Workspace session id (URL segment). */
  sid: string;
  /** Backend stage id (`def.backendStage ?? def.id`). */
  stage: string;
  /** Tool label for error prose only ('ansible' | 'chef' | 'puppet'). */
  tool: string;
  /** Project whose bindings/run rows the stage executes against. */
  projectId?: string | null;
  authToken: string;
  signal?: AbortSignal;
  attempt?: number;
  /**
   * v1 does NOT flush editor buffers into CM workspaces (follow-up card);
   * when supplied, files travel anyway and the server discloses
   * `files_ignored` rather than dropping them silently.
   */
  files?: Array<{ path: string; content: string }>;
}

/** Typed transport failure carrying the verbatim server reason. */
export class CmStageTransportError extends Error {
  readonly status: number;
  readonly res: Response;

  constructor(message: string, res: Response) {
    super(message);
    this.name = 'CmStageTransportError';
    this.status = res.status;
    this.res = res;
  }
}

/**
 * The single fetch for one CM stage run.
 *
 * Returns the parsed TofuStageResult-shaped body. Throws
 * {@link CmStageTransportError} on any non-2xx (message built by the shared
 * `describeTransportError`, i.e. the server's own reason verbatim) AND when a
 * 2xx body is unparsable (message carries the HTTP status — the caller
 * surfaces it honestly as a failed stage; never as success).
 */
export async function requestCmStage(
  options: CmStageRequestOptions
): Promise<TofuStageResult> {
  const body: Record<string, unknown> = { attempt: options.attempt ?? 1 };
  if (options.projectId) {
    body.project_id = options.projectId;
  }
  if (options.files !== undefined) {
    body.files = options.files;
  }

  const res = await fetch(CM_STAGE_ENDPOINT(options.sid, options.stage), {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${options.authToken}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(body),
    signal: options.signal,
  });

  if (!res.ok) {
    throw new CmStageTransportError(
      await describeTransportError(res, options.stage),
      res
    );
  }

  let parsed: unknown = null;
  try {
    parsed = await res.json();
  } catch (parseErr) {
    console.debug('[cm-stages] unreadable CM stage result:', parseErr);
  }
  if (!parsed || typeof parsed !== 'object') {
    throw new CmStageTransportError(
      `cm ${options.stage} returned no parsable stage result (HTTP ${res.status}).`,
      res
    );
  }
  return parsed as TofuStageResult;
}

export default {
  CM_STAGE_ENDPOINT,
  isCmStageUnavailable,
  requestCmStage,
  CmStageTransportError,
};
