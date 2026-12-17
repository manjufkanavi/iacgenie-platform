// SPDX-License-Identifier: MPL-2.0
/**
 * Notification bell failure honesty.
 *
 * The service is a hoisted double (no fetch, no network); every assertion is
 * about what the user can SEE when the feed misbehaves:
 *
 *   1. healthy feed -> red unread badge, no warning dot;
 *   2. dead feed    -> amber warning dot + aria-label says "feed unavailable";
 *   3. stale list under a dead feed -> the outage banner still renders;
 *   4. recovery     -> next successful poll clears the warning state.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import NotificationBell from '../layout/NotificationBell';

const notification = vi.hoisted(() => ({
  listNotifications: vi.fn(),
  markRead: vi.fn(),
  markAllRead: vi.fn(),
}));

vi.mock('../services/notificationService', () => ({
  __esModule: true,
  notificationService: {
    listNotifications: (...args: unknown[]) => notification.listNotifications(...args),
    markRead: (...args: unknown[]) => notification.markRead(...args),
    markAllRead: (...args: unknown[]) => notification.markAllRead(...args),
  },
  default: {
    listNotifications: (...args: unknown[]) => notification.listNotifications(...args),
    markRead: (...args: unknown[]) => notification.markRead(...args),
    markAllRead: (...args: unknown[]) => notification.markAllRead(...args),
  },
}));

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

const makeItem = (id: string, read_at: string | null = null) => ({
  id,
  kind: 'info',
  severity: 'low',
  title: `Alert ${id}`,
  body: `Body ${id}`,
  workspace_id: null,
  project_id: null,
  drift_event_id: null,
  proposal_id: null,
  read_at,
  created_at: new Date().toISOString(),
});

/** Reports the router's current search string — must be a COMPONENT: the route
 * element JSX is built in the test body, where hooks may not run inline. */
const SearchProbe = () => {
  return <span data-testid="probe-search">{useLocation().search}</span>;
};

const bell = () =>
  render(
    <MemoryRouter>
      <NotificationBell />
    </MemoryRouter>,
  );

describe('NotificationBell', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('shows the red unread badge and no warning dot on a healthy feed', async () => {
    notification.listNotifications.mockResolvedValue({
      items: [makeItem('n-1'), makeItem('n-2'), makeItem('n-3', new Date().toISOString())],
      total: 3,
      unread: 2,
    });

    bell();

    await waitFor(() => {
      expect(screen.getByTestId('notifications-unread-count')).toHaveTextContent('2');
    });
    expect(screen.queryByTestId('notifications-feed-error')).toBeNull();
    expect(screen.getByTestId('top-bar-notifications')).toHaveAttribute(
      'aria-label',
      'View notifications, 2 unread',
    );
  });

  it('shows an amber warning dot and honest aria-label when the feed rejects', async () => {
    notification.listNotifications.mockRejectedValue(new Error('NOTIFICATIONS_QUERY_FAILED'));

    bell();

    await waitFor(() => {
      expect(screen.getByTestId('notifications-feed-error')).toBeTruthy();
    });
    expect(screen.queryByTestId('notifications-unread-count')).toBeNull();
    expect(
      screen.getByTestId('top-bar-notifications').getAttribute('aria-label'),
    ).toContain('feed unavailable');
  });

  it('keeps showing the outage banner over a stale list after a later rejection', async () => {
    notification.listNotifications
      .mockResolvedValueOnce({
        items: [makeItem('n-1', new Date().toISOString())],
        total: 1,
        unread: 0,
      })
      .mockRejectedValue(new Error('NOTIFICATIONS_QUERY_FAILED'));

    bell();

    // First poll succeeds: no badge, no dot. Rows live inside the dropdown.
    await waitFor(() => {
      expect(notification.listNotifications).toHaveBeenCalledTimes(1);
    });
    expect(screen.queryByTestId('notifications-feed-error')).toBeNull();

    // Second poll fails while the stale list is still in state (focus re-polls).
    fireEvent.focus(window);
    await waitFor(() => {
      expect(notification.listNotifications).toHaveBeenCalledTimes(2);
    });
    await waitFor(() => {
      expect(screen.getByTestId('notifications-feed-error')).toBeTruthy();
    });

    // Open the dropdown: the banner must appear ALONGSIDE the stale row.
    fireEvent.click(screen.getByTestId('top-bar-notifications'));
    expect(screen.getByTestId('notifications-error').textContent).toContain('unavailable');
    expect(screen.getByTestId('notification-row-n-1')).toBeTruthy();
  });

  it('clears the warning state when a later poll succeeds after a window focus event', async () => {
    notification.listNotifications
      .mockRejectedValueOnce(new Error('NOTIFICATIONS_QUERY_FAILED'))
      .mockResolvedValue({
        items: [makeItem('n-9')],
        total: 1,
        unread: 1,
      });

    bell();

    await waitFor(() => {
      expect(screen.getByTestId('notifications-feed-error')).toBeTruthy();
    });

    // Window-focus listener re-polls; the mock now resolves.
    fireEvent.focus(window);

    await waitFor(() => {
      expect(screen.queryByTestId('notifications-feed-error')).toBeNull();
    });
    expect(await screen.findByTestId('notifications-unread-count')).toHaveTextContent('1');
    expect(screen.getByTestId('top-bar-notifications')).toHaveAttribute(
      'aria-label',
      'View notifications, 1 unread',
    );
  });

  it('renders a drift alert row and deep-links to the drift workspace when clicked', async () => {
    // T10 (kanban t_ba15589a): the bell must SHOW the drift notification and
    // route to the event. The component derives the route from kind +
    // drift_event_id (no link column), so this pins the existing wiring
    // against a regression - NO component change accompanies it.
    notification.listNotifications.mockResolvedValue({
      items: [
        {
          ...makeItem('n-drift'),
          kind: 'drift_alert',
          severity: 'critical',
          drift_event_id: 'evt-9',
        },
      ],
      total: 1,
      unread: 1,
    });

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route path="/" element={<NotificationBell />} />
          <Route path="/drift" element={<div data-testid="inbox-landed"><SearchProbe /></div>} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByTestId('notifications-unread-count')).toHaveTextContent('1');
    });

    fireEvent.click(screen.getByTestId('top-bar-notifications'));
    const row = screen.getByTestId('notification-row-n-drift');
    expect(row.textContent).toContain('Alert n-drift');

    fireEvent.click(row);
    await waitFor(() => {
      expect(screen.getByTestId('inbox-landed')).toBeTruthy();
    });
    expect(screen.getByTestId('probe-search').textContent).toBe('?event=evt-9');
    expect(row.className).toContain('cursor-pointer');
  });

  it('renders a proposal_created row and deep-links to the proposal in the workspace (T8)', async () => {
    notification.listNotifications.mockResolvedValue({
      items: [{ ...makeItem('n-prop'), kind: 'proposal_created', severity: 'info', proposal_id: 'prop-7' }],
      total: 1,
      unread: 1,
    });

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route path="/" element={<NotificationBell />} />
          <Route path="/drift" element={<div data-testid="workspace-landed"><SearchProbe /></div>} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByTestId('notifications-unread-count')).toHaveTextContent('1');
    });

    fireEvent.click(screen.getByTestId('top-bar-notifications'));
    const row = screen.getByTestId('notification-row-n-prop');
    expect(row.className).toContain('cursor-pointer');

    fireEvent.click(row);
    await waitFor(() => {
      expect(screen.getByTestId('workspace-landed')).toBeTruthy();
    });
    expect(screen.getByTestId('probe-search').textContent).toBe('?proposal=prop-7');
  });
});
