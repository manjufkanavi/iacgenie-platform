// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for the notification inbox and the drift alert channels
 * (EVOLUTION-PLAN §F2.8, backed by `routers/notifications.py`).
 *
 * Contract consumed here:
 *   GET  /api/notifications?unreadOnly=&limit=&offset=  -> { items, total, unread }
 *   POST /api/notifications/<id>/read                   -> { id, read }
 *   POST /api/notifications/read-all                    -> { updated }
 *   GET  /api/notifications/alert-settings?workspace_id=&project_id= -> { settings, configured }
 *   PUT  /api/notifications/alert-settings              -> { settings, configured }
 *   POST /api/notifications/alert-settings/test         -> { results, dispatched, reason }
 *
 * FETCH IDIOM: identical to `services/driftService.ts` — `API_BASE`, bearer headers,
 * and a thrown `Error` carrying the server's authored `detail.message`.
 *
 * THE SECRET NEVER COMES BACK
 * ----------------------------
 * `DriftAlertSettings.webhookSigned` reports WHETHER a signing secret is stored;
 * the value itself is never transmitted to a browser. A settings GET rendered in a
 * page must not hand any reader the ability to forge alerts a receiver would accept.
 *
 * CHAT ENDPOINTS COME BACK MASKED TOO (P5.5)
 * -------------------------------------------
 * A Slack/Teams incoming-webhook URL embeds the token that authorises posting as
 * the platform, so `slack_webhook_url` / `teams_webhook_url` are server-side
 * masks (`https://hooks.slack.com/***`) paired with a `*_webhook_set` presence
 * flag. Writes therefore follow the same rule as the signing secret: OMIT to keep
 * the stored endpoint, send `''` to clear it. Posting the mask back verbatim is
 * refused by the API rather than stored as a bogus endpoint.
 */
import { API_BASE } from '../apiBase';
import { getAuthHeaders } from './authHeaders';

export type NotificationKind = 'drift_alert' | string;

export interface AppNotification {
  id: string;
  kind: NotificationKind;
  severity: string | null;
  title: string;
  body: string | null;
  workspace_id: string | null;
  project_id: string | null;
  /** Soft reference into the drift inbox; powers the bell's deep link. */
  drift_event_id: string | null;
  /** Soft reference into the proposals inbox; powers the bell's proposal deep link. */
  proposal_id: string | null;
  /** NULL until opened — the badge counts these. */
  read_at: string | null;
  created_at: string;
}

export interface NotificationPage {
  items: AppNotification[];
  total: number;
  /** Independent of `unreadOnly`: the badge must not contradict the list. */
  unread: number;
}

export type DriftAlertMinSeverity = 'low' | 'medium' | 'high' | 'critical';

export interface DriftAlertSettings {
  workspace_id: string;
  /** '' is the WORKSPACE-level row every project inherits. */
  project_id: string;
  notify_bell: boolean;
  email_enabled: boolean;
  email_recipients: string[];
  webhook_enabled: boolean;
  webhook_url: string | null;
  /** Presence flag only — the secret itself is never returned. */
  webhook_signed: boolean;
  /** Slack channel (P5.5). Displayed value is MASKED, never the credential. */
  slack_enabled: boolean;
  slack_webhook_url: string | null;
  slack_webhook_set: boolean;
  /** Microsoft Teams channel (P5.5). Same masking rule as Slack. */
  teams_enabled: boolean;
  teams_webhook_url: string | null;
  teams_webhook_set: boolean;
  min_severity: DriftAlertMinSeverity;
  cooldown_minutes: number;
}

/** Wire shape for PUT/test: recipients travel as an ARRAY, booleans explicit. */
export interface DriftAlertSettingsRequest {
  workspace_id: string;
  project_id?: string;
  notify_bell: boolean;
  email_enabled: boolean;
  email_recipients: string[];
  webhook_enabled: boolean;
  webhook_url?: string | null;
  webhook_secret?: string | null;
  slack_enabled: boolean;
  /** `null`/omitted KEEPS the stored endpoint; `''` clears it. */
  slack_webhook_url?: string | null;
  teams_enabled: boolean;
  teams_webhook_url?: string | null;
  min_severity: DriftAlertMinSeverity;
  cooldown_minutes: number;
}

/** The dispatcher's CLOSED channel vocabulary (mirrors `services/drift/notifier.py`). */
export type AlertChannelName = 'bell' | 'email' | 'webhook' | 'slack' | 'teams';

export type AlertChannelStatus = 'sent' | 'skipped' | 'failed';

export interface AlertChannelResult {
  channel: AlertChannelName;
  status: AlertChannelStatus;
  /** Recipient, recipient count, or a MASKED endpoint for chat channels. */
  target: string;
  detail: string;
}

export interface AlertTestResult {
  results: Record<AlertChannelName, AlertChannelResult>;
  dispatched: boolean;
  reason: string | null;
  trigger: string;
  channels_expected: string[];
}

const jsonHeaders = (): Record<string, string> => ({
  ...getAuthHeaders(),
  'Content-Type': 'application/json',
});

const failure = async (response: Response, verb: string): Promise<never> => {
  let detail = '';
  try {
    const body = await response.json();
    detail =
      body?.detail?.message ||
      body?.message ||
      (typeof body?.detail === 'string' ? body.detail : '');
  } catch {
    detail = '';
  }
  throw new Error(detail || `Failed to ${verb}: ${response.statusText}`);
};

const prune = (params: Record<string, string | undefined>): string => {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && String(value).trim() !== '') {
      search.set(key, String(value));
    }
  });
  const query = search.toString();
  return query ? `?${query}` : '';
};

const getJson = async <T>(url: string, verb: string): Promise<T> => {
  const response = await fetch(url, { headers: getAuthHeaders() });
  if (!response.ok) await failure(response, verb);
  return (await response.json()) as T;
};

const sendJson = async <T>(
  url: string,
  method: 'POST' | 'PUT',
  body: unknown,
  verb: string,
): Promise<T> => {
  const response = await fetch(url, {
    method,
    headers: jsonHeaders(),
    body: JSON.stringify(body ?? {}),
  });
  if (!response.ok) await failure(response, verb);
  return (await response.json()) as T;
};

export const notificationService = {
  /** My notifications, newest first, with the unread count. */
  async listNotifications(options: {
    unreadOnly?: boolean;
    limit?: number;
    offset?: number;
  } = {}): Promise<NotificationPage> {
    const query = prune({
      unread_only: options.unreadOnly ? 'true' : '',
      limit: options.limit === undefined ? '' : String(options.limit),
      offset: options.offset === undefined ? '' : String(options.offset),
    });
    return getJson<NotificationPage>(
      `${API_BASE}/api/notifications${query}`,
      'load notifications',
    );
  },

  /** Mark one read. Idempotent server-side; a miss is a 404. */
  async markRead(id: string): Promise<{ id: string; read: boolean }> {
    return sendJson(
      `${API_BASE}/api/notifications/${encodeURIComponent(id)}/read`,
      'POST',
      {},
      'mark the notification as read',
    );
  },

  /** Mark every unread notification of mine read; reports how many moved. */
  async markAllRead(): Promise<{ updated: number }> {
    return sendJson(`${API_BASE}/api/notifications/read-all`, 'POST', {}, 'mark notifications read');
  },

  /**
   * Effective channel policy for a scope (falls back project -> workspace -> defaults).
   *
   * Takes the WORKSPACE id because that is half the settings key: a policy lookup
   * with no sandbox named cannot identify a row, and answering with invented
   * defaults would let the UI render a confident fiction.
   */
  async getAlertSettings(
    workspaceId: string,
    projectId?: string,
  ): Promise<{ settings: DriftAlertSettings; configured: boolean }> {
    return getJson(
      `${API_BASE}/api/notifications/alert-settings${prune({
        workspace_id: workspaceId,
        project_id: projectId ?? '',
      })}`,
      'load the alert settings',
    );
  },

  /** Persist the policy (owner/admin only server-side). */
  async saveAlertSettings(
    request: DriftAlertSettingsRequest,
  ): Promise<{ settings: DriftAlertSettings; configured: boolean }> {
    return sendJson(
      `${API_BASE}/api/notifications/alert-settings`,
      'PUT',
      request,
      'save the alert settings',
    );
  },

  /** Fire one synthetic CRITICAL alert through the configured channels. */
  async testAlertSettings(
    request: DriftAlertSettingsRequest,
  ): Promise<AlertTestResult> {
    return sendJson(
      `${API_BASE}/api/notifications/alert-settings/test`,
      'POST',
      request,
      'send the test alert',
    );
  },
};

export default notificationService;
