// SPDX-License-Identifier: MPL-2.0
/**
 * Alert channels panel (EVOLUTION-PLAN F2.8) — who hears about drift, and how.
 *
 * Slides over the Drift Inbox. Three channels, one policy row per
 * ``(workspace, project)`` scope:
 *
 *   bell     in-app notifications for owners/admins (always available, on by default)
 *   email    SMTP2GO, opt-in, comma-separated recipients
 *   webhook  outbound HMAC-signed `drift.detected` POST, opt-in
 *   slack    Slack incoming webhook, Block Kit card (P5.5), opt-in
 *   teams    Microsoft Teams incoming webhook, MessageCard (P5.5), opt-in
 *
 * Plus the two knobs that decide SIGNAL versus NOISE: ``min_severity`` (threshold)
 * and ``cooldown_minutes`` (spacing). "Send test alert" fires one synthetic CRITICAL
 * event through the CURRENT FORM VALUES and renders a per-channel pill, because
 * "saved" and "working" are otherwise indistinguishable until real drift wakes
 * somebody up.
 *
 * READ-ONLY FOR NON-ADMINS: the server refuses the write (403 ADMIN_REQUIRED), so
 * the form degrades to a summary with an explanatory note rather than inviting an
 * action that cannot succeed. The signing SECRET is never displayed — the backend
 * does not send it; only ``webhookSigned`` says one is stored.
 *
 * CHAT URLS FOLLOW THE SAME RULE, ONE STEP LOUDER (P5.5)
 * -------------------------------------------------------
 * A Slack/Teams webhook URL IS a credential, so the API returns a mask
 * (`https://hooks.slack.com/***`) plus a presence flag. The inputs therefore start
 * EMPTY and say what is stored underneath them: leaving one blank keeps the
 * endpoint, typing a new one replaces it, and "Forget" deletes it deliberately.
 * Prefilling the box with the mask would invite the operator to save the mask as
 * if it were a URL — which the API rightly refuses.
 */
import React, { useCallback, useEffect, useState } from 'react';
import toast from 'react-hot-toast';
import { X } from 'lucide-react';

import Button from '../ui/Button';
import Select from '../ui/Select';
import { Skeleton } from '../ui/Skeleton';
import { notificationService } from '../services/notificationService';
import type {
  AlertChannelResult,
  DriftAlertMinSeverity,
  DriftAlertSettings,
  DriftAlertSettingsRequest,
} from '../services/notificationService';
import { useAppStore } from '../store/useAppStore';

const SEVERITY_OPTIONS: DriftAlertMinSeverity[] = ['low', 'medium', 'high', 'critical'];

const CHANNEL_ORDER: Array<AlertChannelResult['channel']> = [
  'bell',
  'email',
  'webhook',
  'slack',
  'teams',
];

/** Placeholder grammar shared by both chat endpoints (mask + provenance). */
const chatPlaceholder = (masked: string | null, fallback: string): string =>
  masked ? `stored — ${masked} (leave blank to keep)` : fallback;

const pillClasses = (status: AlertChannelResult['status']): string => {
  switch (status) {
    case 'sent':
      return 'bg-emerald-100 text-emerald-800 border-emerald-200';
    case 'failed':
      return 'bg-red-100 text-red-800 border-red-200';
    default:
      return 'bg-slate-100 text-slate-700 border-slate-200';
  }
};

/**
 * Resolve one chat-endpoint field for the wire.
 *
 * `''` is a DELIBERATE deletion (the operator pressed Forget), `null` is silence
 * (keep whatever the server holds) - the two must not blur, because the browser
 * was never shown the stored credential and cannot resend it.
 */
const chatUrlSubmission = (draft: string, forgotten: boolean): string | null => {
  const typed = draft.trim();
  if (forgotten && !typed) return '';
  return typed || null;
};

interface DriftAlertChannelsPanelProps {
  /** Sandbox whose policy is being edited; '' disables the form (no scope). */
  workspaceId: string;
  onClose: () => void;
}

const DriftAlertChannelsPanel: React.FC<DriftAlertChannelsPanelProps> = ({
  workspaceId,
  onClose,
}) => {
  const isAdmin = useAppStore((state) => state.isAdmin);
  const canConfigure = isAdmin();

  const [loadState, setLoadState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [loadError, setLoadError] = useState<string>('');
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [results, setResults] = useState<Record<string, AlertChannelResult> | null>(null);

  const [notifyBell, setNotifyBell] = useState(true);
  const [emailEnabled, setEmailEnabled] = useState(false);
  const [recipients, setRecipients] = useState('');
  const [webhookEnabled, setWebhookEnabled] = useState(false);
  const [webhookUrl, setWebhookUrl] = useState('');
  const [webhookSecret, setWebhookSecret] = useState('');
  const [minSeverity, setMinSeverity] = useState<DriftAlertMinSeverity>('high');
  const [cooldownMinutes, setCooldownMinutes] = useState(60);
  const [hadStoredSecret, setHadStoredSecret] = useState(false);
  const [slackEnabled, setSlackEnabled] = useState(false);
  const [slackUrl, setSlackUrl] = useState('');
  const [slackStored, setSlackStored] = useState<string | null>(null);
  const [slackForgotten, setSlackForgotten] = useState(false);
  const [teamsEnabled, setTeamsEnabled] = useState(false);
  const [teamsUrl, setTeamsUrl] = useState('');
  const [teamsStored, setTeamsStored] = useState<string | null>(null);
  const [teamsForgotten, setTeamsForgotten] = useState(false);

  const applySettings = useCallback((settings: DriftAlertSettings) => {
    setNotifyBell(Boolean(settings.notify_bell));
    setEmailEnabled(Boolean(settings.email_enabled));
    setRecipients((settings.email_recipients ?? []).join(', '));
    setWebhookEnabled(Boolean(settings.webhook_enabled));
    setWebhookUrl(settings.webhook_url ?? '');
    setHadStoredSecret(Boolean(settings.webhook_signed));
    setSlackEnabled(Boolean(settings.slack_enabled));
    setSlackStored(settings.slack_webhook_set ? settings.slack_webhook_url ?? null : null);
    setTeamsEnabled(Boolean(settings.teams_enabled));
    setTeamsStored(settings.teams_webhook_set ? settings.teams_webhook_url ?? null : null);
    setMinSeverity(settings.min_severity ?? 'high');
    setCooldownMinutes(Number(settings.cooldown_minutes ?? 60));
  }, []);

  const load = useCallback(async () => {
    if (!workspaceId) {
      setLoadState('ready');
      return;
    }
    setLoadState('loading');
    setLoadError('');
    try {
      const payload = await notificationService.getAlertSettings(workspaceId);
      applySettings(payload.settings);
      setLoadState('ready');
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : 'unknown error');
      setLoadState('error');
    }
  }, [applySettings, workspaceId]);

  useEffect(() => {
    void load();
  }, [load]);

  const buildRequest = (): DriftAlertSettingsRequest => ({
    workspace_id: workspaceId,
    notify_bell: notifyBell,
    email_enabled: emailEnabled,
    email_recipients: recipients
      .split(',')
      .map((entry) => entry.trim())
      .filter(Boolean),
    webhook_enabled: webhookEnabled,
    webhook_url: webhookUrl.trim() || null,
    // Blank means KEEP the stored secret (the backend treats omission that way).
    webhook_secret: webhookSecret.trim() ? webhookSecret.trim() : null,
    // Chat endpoints: a typed URL REPLACES, "Forget" CLEARS, blank KEEPS. Sending
    // the masked placeholder back would store a string that is not a URL at all.
    slack_enabled: slackEnabled,
    slack_webhook_url: chatUrlSubmission(slackUrl, slackForgotten),
    teams_enabled: teamsEnabled,
    teams_webhook_url: chatUrlSubmission(teamsUrl, teamsForgotten),
    min_severity: minSeverity,
    cooldown_minutes: Number.isFinite(cooldownMinutes) ? Math.max(0, cooldownMinutes) : 60,
  });

  const handleSave = async () => {
    setSaving(true);
    try {
      const payload = await notificationService.saveAlertSettings(buildRequest());
      applySettings(payload.settings);
      setWebhookSecret('');
      // Drafts are consumed: the server now holds the new state and the boxes go
      // back to saying what is stored rather than pretending to be editable.
      setSlackUrl('');
      setSlackForgotten(false);
      setTeamsUrl('');
      setTeamsForgotten(false);
      toast.success('Alert channels saved.');
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not save the alert channels.');
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    setTesting(true);
    try {
      const payload = await notificationService.testAlertSettings(buildRequest());
      setResults(payload.results ?? {});
      if (payload.dispatched) {
        toast.success('Test alert dispatched — check the bell, inbox or endpoint.');
      } else {
        toast.error(`Test alert was not dispatched (${payload.reason ?? 'unknown reason'}).`);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'The test alert failed.');
    } finally {
      setTesting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 bg-black/60 z-40 transition-opacity"
      data-testid="channels-overlay"
      onClick={onClose}
    >
      <div
        className="fixed inset-y-0 right-0 w-full max-w-xl bg-white dark:bg-slate-900 z-50 shadow-2xl overflow-y-auto"
        data-testid="channels-panel"
        onClick={(mouseEvent) => mouseEvent.stopPropagation()}
      >
        <div className="flex items-center justify-between p-4 border-b border-slate-200 dark:border-slate-700">
          <div>
            <h2 className="text-lg font-bold text-slate-900 dark:text-slate-50">Alert channels</h2>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              Scope: {workspaceId || '(no workspace selected)'}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            data-testid="channels-close"
            aria-label="Close alert channels"
            className="p-2 rounded-full text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 focus:outline-none focus:ring-2 focus:ring-brand-primary"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <div className="p-6 space-y-6">
          {loadState === 'loading' ? (
            <div className="space-y-3" data-testid="channels-loading" role="status">
              <Skeleton className="h-5 w-40" />
              <Skeleton className="h-5 w-full" />
              <Skeleton className="h-5 w-2/3" />
            </div>
          ) : loadState === 'error' ? (
            <div className="space-y-3" data-testid="channels-error" role="alert">
              <p className="text-sm font-semibold text-red-600 dark:text-red-400">
                Couldn&apos;t load the alert settings ({loadError}).
              </p>
              <Button variant="secondary" size="sm" onClick={() => void load()}>
                Retry
              </Button>
            </div>
          ) : !workspaceId ? (
            <p className="text-sm text-slate-600 dark:text-slate-300" data-testid="channels-no-workspace">
              Enter a Workspace ID in the inbox first — a channel policy is scoped to one sandbox.
            </p>
          ) : !canConfigure ? (
            <div className="space-y-3" data-testid="channels-readonly">
              <p className="text-sm text-slate-600 dark:text-slate-300">
                Only project owners and admins can change alert channels. Current policy:
              </p>
              <ul className="text-sm text-slate-700 dark:text-slate-200 list-disc pl-5 space-y-1">
                <li>Bell: {notifyBell ? 'on' : 'off'}</li>
                <li>Email: {emailEnabled ? `on (${recipients || 'no recipients'})` : 'off'}</li>
                <li>
                  Webhook: {webhookEnabled ? `on (${webhookUrl || 'no URL'})` : 'off'}
                  {hadStoredSecret ? ', signed' : ''}
                </li>
                <li>
                  Slack: {slackEnabled ? `on (${slackStored || 'no URL'})` : 'off'}
                </li>
                <li>
                  Teams: {teamsEnabled ? `on (${teamsStored || 'no URL'})` : 'off'}
                </li>
                <li>
                  Minimum severity: {minSeverity} · cooldown {cooldownMinutes} minute(s)
                </li>
              </ul>
            </div>
          ) : (
            <>
              {/* Bell */}
              <fieldset className="space-y-2" data-testid="channels-bell-group">
                <legend className="text-sm font-semibold text-slate-700 dark:text-slate-300">
                  In-app bell
                </legend>
                <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-300">
                  <input
                    type="checkbox"
                    data-testid="channels-notify-bell"
                    checked={notifyBell}
                    onChange={(mouseEvent) => setNotifyBell(mouseEvent.target.checked)}
                  />
                  Notify owners and admins in the dashboard bell
                </label>
              </fieldset>

              {/* Email */}
              <fieldset className="space-y-2" data-testid="channels-email-group">
                <legend className="text-sm font-semibold text-slate-700 dark:text-slate-300">
                  Email (SMTP2GO)
                </legend>
                <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-300">
                  <input
                    type="checkbox"
                    data-testid="channels-email-enabled"
                    checked={emailEnabled}
                    onChange={(mouseEvent) => setEmailEnabled(mouseEvent.target.checked)}
                  />
                  Mail drift alerts
                </label>
                <div>
                  <label
                    htmlFor="channels-recipients"
                    className="block text-xs font-medium text-slate-600 dark:text-slate-400 mb-1"
                  >
                    Recipients (comma-separated)
                  </label>
                  <textarea
                    id="channels-recipients"
                    data-testid="channels-recipients"
                    rows={2}
                    value={recipients}
                    onChange={(mouseEvent) => setRecipients(mouseEvent.target.value)}
                    placeholder="ops@example.com, sec@example.com"
                    className="w-full bg-white border border-slate-300 rounded-md py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
                  />
                </div>
              </fieldset>

              {/* Webhook */}
              <fieldset className="space-y-2" data-testid="channels-webhook-group">
                <legend className="text-sm font-semibold text-slate-700 dark:text-slate-300">
                  Signed webhook
                </legend>
                <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-300">
                  <input
                    type="checkbox"
                    data-testid="channels-webhook-enabled"
                    checked={webhookEnabled}
                    onChange={(mouseEvent) => setWebhookEnabled(mouseEvent.target.checked)}
                  />
                  POST <code className="font-mono">drift.detected</code> to an endpoint
                </label>
                <div>
                  <label
                    htmlFor="channels-webhook-url"
                    className="block text-xs font-medium text-slate-600 dark:text-slate-400 mb-1"
                  >
                    Endpoint URL (http/https)
                  </label>
                  <input
                    id="channels-webhook-url"
                    data-testid="channels-webhook-url"
                    value={webhookUrl}
                    onChange={(mouseEvent) => setWebhookUrl(mouseEvent.target.value)}
                    placeholder="https://alerts.example.com/hook"
                    className="w-full bg-white border border-slate-300 rounded-md py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
                  />
                </div>
                <div>
                  <label
                    htmlFor="channels-webhook-secret"
                    className="block text-xs font-medium text-slate-600 dark:text-slate-400 mb-1"
                  >
                    Signing secret {hadStoredSecret ? '(stored — leave blank to keep)' : ''}
                  </label>
                  <input
                    id="channels-webhook-secret"
                    data-testid="channels-webhook-secret"
                    type="password"
                    autoComplete="off"
                    value={webhookSecret}
                    onChange={(mouseEvent) => setWebhookSecret(mouseEvent.target.value)}
                    placeholder={hadStoredSecret ? '•••••••• (unchanged)' : 'optional HMAC secret'}
                    className="w-full bg-white border border-slate-300 rounded-md py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
                  />
                  <p className="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
                    Requests carry <code className="font-mono">X-IACGenie-Timestamp</code> and{' '}
                    <code className="font-mono">X-IACGenie-Signature: sha256=…</code>.
                  </p>
                </div>
              </fieldset>

              {/* Slack (P5.5) */}
              <fieldset className="space-y-2" data-testid="channels-slack-group">
                <legend className="text-sm font-semibold text-slate-700 dark:text-slate-300">
                  Slack
                </legend>
                <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-300">
                  <input
                    type="checkbox"
                    data-testid="channels-slack-enabled"
                    checked={slackEnabled}
                    onChange={(mouseEvent) => setSlackEnabled(mouseEvent.target.checked)}
                  />
                  Post drift alerts to a Slack channel
                </label>
                <div>
                  <label
                    htmlFor="channels-slack-url"
                    className="block text-xs font-medium text-slate-600 dark:text-slate-400 mb-1"
                  >
                    Incoming webhook URL {slackStored ? '(stored — leave blank to keep)' : ''}
                  </label>
                  <div className="flex gap-2">
                    <input
                      id="channels-slack-url"
                      data-testid="channels-slack-url"
                      type="password"
                      autoComplete="off"
                      value={slackUrl}
                      onChange={(mouseEvent) => {
                        setSlackUrl(mouseEvent.target.value);
                        setSlackForgotten(false);
                      }}
                      placeholder={chatPlaceholder(slackStored, 'https://hooks.slack.com/services/…')}
                      className="flex-1 bg-white border border-slate-300 rounded-md py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
                    />
                    {slackStored ? (
                      <Button
                        variant="secondary"
                        size="sm"
                        data-testid="channels-slack-forget"
                        onClick={() => {
                          setSlackUrl('');
                          setSlackForgotten(true);
                        }}
                      >
                        Forget
                      </Button>
                    ) : null}
                  </div>
                  {/* The MASK is the only thing this page ever knew about the URL. */}
                  <p className="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
                    Stored:{' '}
                    <span className="font-mono" data-testid="channels-slack-stored">
                      {slackStored ?? 'not configured'}
                    </span>{' '}
                    — the token stays server-side.
                  </p>
                </div>
              </fieldset>

              {/* Microsoft Teams (P5.5) */}
              <fieldset className="space-y-2" data-testid="channels-teams-group">
                <legend className="text-sm font-semibold text-slate-700 dark:text-slate-300">
                  Microsoft Teams
                </legend>
                <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-300">
                  <input
                    type="checkbox"
                    data-testid="channels-teams-enabled"
                    checked={teamsEnabled}
                    onChange={(mouseEvent) => setTeamsEnabled(mouseEvent.target.checked)}
                  />
                  Post drift alerts to a Teams channel
                </label>
                <div>
                  <label
                    htmlFor="channels-teams-url"
                    className="block text-xs font-medium text-slate-600 dark:text-slate-400 mb-1"
                  >
                    Incoming webhook URL {teamsStored ? '(stored — leave blank to keep)' : ''}
                  </label>
                  <div className="flex gap-2">
                    <input
                      id="channels-teams-url"
                      data-testid="channels-teams-url"
                      type="password"
                      autoComplete="off"
                      value={teamsUrl}
                      onChange={(mouseEvent) => {
                        setTeamsUrl(mouseEvent.target.value);
                        setTeamsForgotten(false);
                      }}
                      placeholder={chatPlaceholder(
                        teamsStored,
                        'https://contoso.webhook.office.com/webhookb2/…',
                      )}
                      className="flex-1 bg-white border border-slate-300 rounded-md py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
                    />
                    {teamsStored ? (
                      <Button
                        variant="secondary"
                        size="sm"
                        data-testid="channels-teams-forget"
                        onClick={() => {
                          setTeamsUrl('');
                          setTeamsForgotten(true);
                        }}
                      >
                        Forget
                      </Button>
                    ) : null}
                  </div>
                  <p className="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
                    Stored:{' '}
                    <span className="font-mono" data-testid="channels-teams-stored">
                      {teamsStored ?? 'not configured'}
                    </span>{' '}
                    — the token stays server-side.
                  </p>
                </div>
              </fieldset>

              {/* Signal vs noise */}
              <div className="grid grid-cols-2 gap-4">
                <Select
                  label="Minimum severity"
                  data-testid="channels-min-severity"
                  value={minSeverity}
                  onChange={(mouseEvent) =>
                    setMinSeverity(mouseEvent.target.value as DriftAlertMinSeverity)
                  }
                >
                  {SEVERITY_OPTIONS.map((severity) => (
                    <option key={severity} value={severity}>
                      {severity} and above
                    </option>
                  ))}
                </Select>
                <div>
                  <label
                    htmlFor="channels-cooldown"
                    className="block text-sm font-medium text-slate-700 dark:text-slate-300 mb-1.5"
                  >
                    Cooldown (minutes)
                  </label>
                  <input
                    id="channels-cooldown"
                    data-testid="channels-cooldown"
                    type="number"
                    min={0}
                    max={10080}
                    value={cooldownMinutes}
                    onChange={(mouseEvent) => setCooldownMinutes(Number(mouseEvent.target.value))}
                    className="w-full bg-white border border-slate-300 rounded-lg py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
                  />
                </div>
              </div>

              {/* Per-channel result pills */}
              {results && (
                <div className="space-y-2" data-testid="channels-results">
                  <h3 className="text-sm font-semibold text-slate-700 dark:text-slate-300">
                    Last test send
                  </h3>
                  <ul className="space-y-1">
                    {CHANNEL_ORDER.map((channel) => {
                      const result = results[channel];
                      return (
                        <li key={channel} className="flex items-center gap-2 text-xs">
                          <span
                            className={`px-2 py-0.5 rounded-full border font-semibold capitalize ${pillClasses(
                              result?.status ?? 'skipped',
                            )}`}
                            data-testid={`channels-pill-${channel}`}
                          >
                            {channel}: {result?.status ?? 'skipped'}
                          </span>
                          <span className="text-slate-500 dark:text-slate-400 truncate">
                            {result?.detail ?? 'not attempted'}
                          </span>
                        </li>
                      );
                    })}
                  </ul>
                </div>
              )}

              <div className="flex gap-2 pt-2 border-t border-slate-200 dark:border-slate-700">
                <Button
                  variant="primary"
                  size="sm"
                  data-testid="channels-save"
                  isLoading={saving}
                  onClick={() => void handleSave()}
                >
                  Save
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="channels-test-send"
                  isLoading={testing}
                  onClick={() => void handleTest()}
                >
                  Send test alert
                </Button>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
};

export default DriftAlertChannelsPanel;
