// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for the monitoring-schedules router.
 *
 * Contract consumed here (implemented server-side by `routers/monitoring.py`):
 *   GET /api/monitoring/schedules?project=<pid>  -> stored view, ALWAYS 200
 *   PUT /api/monitoring/schedules?project=<pid>  -> the stored view again
 *
 * The GET never 404s: a project that has never declared a schedule answers
 * `configured: false` with the PLATFORM DEFAULTS filled in (daily ± 30 min,
 * Layer A only, enabled). The UI must label that state as defaults — showing
 * defaults as if the project chose them is a quiet fiction.
 *
 * PARTIAL UPDATE SEMANTICS
 * ------------------------
 * Every field of the PUT body is OPTIONAL: an omitted key KEEPS the stored
 * value (the server distinguishes "absent" from "explicit null" via
 * `model_fields_set`). Send only what the form actually edits; `cm_adapters`
 * is deliberately omitted by the schedules panel so the stored adapter set
 * survives a cadence-only edit.
 *
 * ERROR IDIOM (F8.6)
 * ------------------
 * Refusals arrive as `{detail:{error,message,code}}` envelopes and are thrown
 * as {@link ApiRequestError} via `readApiError`, so `.status === 403` /
 * `.code === 'MONITORING_MANAGER_REQUIRED'` lets the panel degrade to a
 * read-only summary instead of inventing its own denial sentence.
 */
import { API_BASE } from '../apiBase';
import { getAuthHeaders, readApiError } from './authHeaders';

/** Closed layer vocabulary — pinned by the router (`UNKNOWN_LAYER` otherwise). */
export type MonitoringLayerKey = 'layer_a' | 'layer_b' | 'cm';

/** Closed CM-adapter vocabulary — pinned by the router. */
export type MonitoringCmAdapterKey = 'ansible' | 'chef' | 'puppet';

/** Stored view returned by both verbs; `configured:false` means platform defaults. */
export interface MonitoringSchedule {
  project_id: string;
  /** FALSE => every field below is the platform default, not a stored choice. */
  configured: boolean;
  cadence_hours: number;
  jitter_minutes: number;
  layers_enabled: Record<MonitoringLayerKey, boolean>;
  cm_adapters: Record<MonitoringCmAdapterKey, boolean>;
  enabled: boolean;
  updated_at: string | null;
}

/** Wire body for the PUT — ALL fields optional; omitted => keep stored value. */
export interface MonitoringScheduleUpdate {
  cadence_hours?: number;
  jitter_minutes?: number;
  layers_enabled?: Partial<Record<MonitoringLayerKey, boolean>>;
  cm_adapters?: Partial<Record<MonitoringCmAdapterKey, boolean>>;
  enabled?: boolean;
}

const jsonHeaders = (): Record<string, string> => ({
  ...getAuthHeaders(),
  'Content-Type': 'application/json',
});

const schedulesUrl = (projectId: string): string =>
  `${API_BASE}/api/monitoring/schedules?project=${encodeURIComponent(projectId)}`;

export const monitoringService = {
  /** Current posture for one project — defaults included, always readable. */
  async getSchedule(projectId: string): Promise<MonitoringSchedule> {
    const response = await fetch(schedulesUrl(projectId), { headers: getAuthHeaders() });
    if (!response.ok) throw await readApiError(response, 'Failed to load the monitoring schedule');
    return (await response.json()) as MonitoringSchedule;
  },

  /** Owner/admin-gated write. Only send keys the operator actually changed. */
  async saveSchedule(
    projectId: string,
    update: MonitoringScheduleUpdate,
  ): Promise<MonitoringSchedule> {
    const response = await fetch(schedulesUrl(projectId), {
      method: 'PUT',
      headers: jsonHeaders(),
      body: JSON.stringify(update),
    });
    if (!response.ok) throw await readApiError(response, 'Failed to save the monitoring schedule');
    return (await response.json()) as MonitoringSchedule;
  },
};

export default monitoringService;
