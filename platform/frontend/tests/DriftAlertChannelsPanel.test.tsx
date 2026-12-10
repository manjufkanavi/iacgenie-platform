// SPDX-License-Identifier: MPL-2.0
/**
 * P5.5 — Alert channels ▸ Slack + Teams.
 *
 * Setup mirrors `CmSettingsPanel.test.tsx`: the service is a hoisted double (no
 * fetch, no network) and the store is stubbed, so every assertion is about
 * BEHAVIOUR a user can observe:
 *
 *   1. a stored chat endpoint is displayed as the server's MASK, and the token
 *      itself never enters the DOM (the browser was never trusted with it);
 *   2. saving with a typed URL REPLACES the endpoint, saving with a blank one
 *      KEEPS it (`null`), and "Forget" CLEARS it (`''`) — three intents, three
 *      distinct wire values, because the form cannot resend what it cannot read;
 *   3. a test send renders a pill for EVERY channel in the dispatcher's
 *      vocabulary, chat included;
 *   4. a read-only visitor sees the policy in words but no controls.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import DriftAlertChannelsPanel from '../components/DriftAlertChannelsPanel';

const WORKSPACE = 'ws-alpha-0001';
const SLACK_MASK = 'https://hooks.slack.com/***';
const SLACK_TOKEN_URL = 'https://hooks.slack.com/services/T00000/B00000/sEcRaT-slack-token';
const TEAMS_MASK = 'https://acme.webhook.office.com/***';

const notifications = vi.hoisted(() => ({
  getAlertSettings: vi.fn(),
  saveAlertSettings: vi.fn(),
  testAlertSettings: vi.fn(),
}));

const access = vi.hoisted(() => ({ isAdmin: (): boolean => true }));

vi.mock('../services/notificationService', () => ({
  __esModule: true,
  notificationService: {
    getAlertSettings: (...args: unknown[]) => notifications.getAlertSettings(...args),
    saveAlertSettings: (...args: unknown[]) => notifications.saveAlertSettings(...args),
    testAlertSettings: (...args: unknown[]) => notifications.testAlertSettings(...args),
  },
  default: {
    getAlertSettings: (...args: unknown[]) => notifications.getAlertSettings(...args),
  },
}));

vi.mock('../store/useAppStore', () => ({
  __esModule: true,
  useAppStore: (selector: (state: typeof access) => unknown) => selector(access),
}));

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

const SETTINGS = {
  workspace_id: WORKSPACE,
  project_id: '',
  notify_bell: true,
  email_enabled: false,
  email_recipients: [],
  webhook_enabled: false,
  webhook_url: null,
  webhook_signed: false,
  slack_enabled: true,
  slack_webhook_url: SLACK_MASK,
  slack_webhook_set: true,
  teams_enabled: false,
  teams_webhook_url: null,
  teams_webhook_set: false,
  min_severity: 'high' as const,
  cooldown_minutes: 60,
};

const RESULTS = {
  bell: { channel: 'bell', status: 'sent', target: '2', detail: '2 recipient(s)' },
  email: { channel: 'email', status: 'skipped', target: '', detail: 'email_disabled' },
  webhook: { channel: 'webhook', status: 'skipped', target: '', detail: 'webhook_disabled' },
  slack: { channel: 'slack', status: 'sent', target: SLACK_MASK, detail: 'HTTP 200' },
  teams: { channel: 'teams', status: 'skipped', target: '', detail: 'teams_disabled' },
};

describe('DriftAlertChannelsPanel (Slack + Teams)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    access.isAdmin = () => true;
    notifications.getAlertSettings.mockResolvedValue({ settings: SETTINGS, configured: true });
    notifications.saveAlertSettings.mockResolvedValue({ settings: SETTINGS, configured: true });
    notifications.testAlertSettings.mockResolvedValue({
      results: RESULTS,
      dispatched: true,
      reason: null,
      trigger: 'drift:test',
      channels_expected: ['bell', 'email', 'webhook', 'slack', 'teams'],
    });
  });

  const mount = async () => {
    render(<DriftAlertChannelsPanel workspaceId={WORKSPACE} onClose={() => undefined} />);
    await waitFor(() => expect(screen.queryByTestId('channels-loading')).toBeNull());
  };

  it('shows the masked endpoint and never the token', async () => {
    await mount();

    expect(screen.getByTestId('channels-slack-group')).toBeTruthy();
    expect(screen.getByTestId('channels-teams-group')).toBeTruthy();
    expect(screen.getByTestId('channels-slack-stored').textContent).toContain(SLACK_MASK);
    expect(document.body.innerHTML).not.toContain('sEcRaT-slack-token');
    expect(screen.getByTestId('channels-slack-enabled')).toBeTruthy();
    expect(screen.getByTestId('channels-teams-enabled')).toBeTruthy();
  });

  it('saves a typed Slack URL and omits the untouched Teams one', async () => {
    await mount();

    fireEvent.click(screen.getByTestId('channels-teams-enabled'));
    fireEvent.change(screen.getByTestId('channels-slack-url'), {
      target: { value: SLACK_TOKEN_URL },
    });
    fireEvent.click(screen.getByTestId('channels-save'));

    await waitFor(() => expect(notifications.saveAlertSettings).toHaveBeenCalledTimes(1));
    const request = notifications.saveAlertSettings.mock.calls[0][0];
    expect(request.slack_enabled).toBe(true);
    expect(request.slack_webhook_url).toBe(SLACK_TOKEN_URL);
    expect(request.teams_enabled).toBe(true);
    // Untouched box => KEEP what the server holds; the mask must never be sent.
    expect(request.teams_webhook_url).toBeNull();
    expect(JSON.stringify(request)).not.toContain('*');
  });

  it('clears a stored endpoint only when Forget is pressed', async () => {
    await mount();

    fireEvent.click(screen.getByTestId('channels-slack-forget'));
    fireEvent.click(screen.getByTestId('channels-save'));

    await waitFor(() => expect(notifications.saveAlertSettings).toHaveBeenCalledTimes(1));
    expect(notifications.saveAlertSettings.mock.calls[0][0].slack_webhook_url).toBe('');
  });

  it('keeps a stored Teams endpoint masked and out of the input', async () => {
    notifications.getAlertSettings.mockResolvedValueOnce({
      settings: {
        ...SETTINGS,
        teams_enabled: true,
        teams_webhook_url: TEAMS_MASK,
        teams_webhook_set: true,
      },
      configured: true,
    });

    await mount();

    expect(screen.getByTestId('channels-teams-stored').textContent).toContain(TEAMS_MASK);
    // The box starts EMPTY: prefilled-with-mask would invite saving the mask as a URL.
    expect((screen.getByTestId('channels-teams-url') as HTMLInputElement).value).toBe('');
  });

  it('renders a pill for every channel including slack and teams', async () => {
    await mount();

    fireEvent.click(screen.getByTestId('channels-test-send'));

    await waitFor(() => expect(notifications.testAlertSettings).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByTestId('channels-pill-slack')).toBeTruthy());
    expect(screen.getByTestId('channels-pill-teams').textContent).toContain('skipped');
    expect(screen.getByTestId('channels-pill-slack').textContent).toContain('sent');
  });

  it('degrades to a read-only summary for a non-admin', async () => {
    access.isAdmin = () => false;

    await mount();

    expect(screen.getByTestId('channels-readonly')).toBeTruthy();
    expect(screen.queryByTestId('channels-slack-url')).toBeNull();
    expect(screen.getByTestId('channels-readonly').textContent).toContain('Slack: on');
    expect(screen.getByTestId('channels-readonly').textContent).toContain('Teams: off');
  });
});
