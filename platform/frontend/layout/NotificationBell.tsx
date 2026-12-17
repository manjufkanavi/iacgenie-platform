// SPDX-License-Identifier: MPL-2.0
/**
 * Notification bell (EVOLUTION-PLAN F2.8) — the dashboard's front door for alerts.
 *
 * These used to be HARDCODED rows ("Invoice Paid", "Clarification Required"), which
 * is worse than an empty bell: it teaches people that the badge is decoration. They
 * now come from `/api/notifications` (migration 039), polled every 60s and on window
 * focus — minutes of staleness is fine for an alert bell, and no WebSocket is worth
 * the operational weight.
 *
 * DEGRADATION IS PART OF THE DESIGN
 * ---------------------------------
 * This component lives in the TopBar. If the notifications endpoint is down, the
 * badge simply disappears and the dropdown says so; it must NEVER take the chrome
 * down with it. Hence: no throwing effects, no suspense boundary, quiet console
 * diagnostics.
 *
 * Optimistic updates with revert-on-failure keep clicking responsive, and a failed
 * mutation is rolled back rather than leaving the UI describing a state the server
 * does not hold.
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Bell, Check, Trash } from 'lucide-react';
import toast from 'react-hot-toast';

import { notificationService } from '../services/notificationService';
import type { AppNotification } from '../services/notificationService';

/** Poll interval. Freshness tolerance for an alert bell is minutes, not millis. */
const POLL_INTERVAL_MS = 60_000;

/** How many rows the dropdown fetches at once (the server clamps to 100). */
const FEED_LIMIT = 20;

interface AlertNotification {
  id: string;
  title: string;
  message: string;
  time: string;
  unread: boolean;
  type: 'info' | 'success' | 'warning' | 'error';
  /** Carried through so a drift alert can deep-link to the workspace. */
  kind: string;
  driftEventId: string | null;
  /** Carried through so a proposal_created alert can deep-link to the workspace. */
  proposalId: string | null;
}

/** Severity -> dot colour vocabulary. Critical and high read as urgent. */
const typeForSeverity = (severity: string | null): AlertNotification['type'] => {
  switch ((severity ?? '').toLowerCase()) {
    case 'critical':
    case 'high':
      return 'error';
    case 'medium':
      return 'warning';
    default:
      return 'info';
  }
};

/** Compact relative time — "3m ago" beats a timestamp inside a 320px dropdown. */
const relativeTime = (iso: string): string => {
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  const seconds = Math.round((Date.now() - moment.getTime()) / 1000);
  if (seconds < 60) return `${Math.max(seconds, 0)}s ago`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
};

const toViewModel = (notification: AppNotification): AlertNotification => ({
  id: notification.id,
  title: notification.title,
  message: notification.body ?? '',
  time: relativeTime(notification.created_at),
  unread: !notification.read_at,
  type: typeForSeverity(notification.severity),
  kind: String(notification.kind ?? ''),
  driftEventId: notification.drift_event_id,
  proposalId: notification.proposal_id,
});

const NotificationBell: React.FC = () => {
  const navigate = useNavigate();
  const [isOpen, setIsOpen] = useState(false);
  const dropdownRef = useRef<HTMLDivElement>(null);
  const [notifications, setNotifications] = useState<AlertNotification[]>([]);
  const [unreadCount, setUnreadCount] = useState(0);
  const [loadError, setLoadError] = useState<string>('');

  const refresh = useCallback(async () => {
    try {
      const page = await notificationService.listNotifications({ limit: FEED_LIMIT });
      setNotifications((page.items ?? []).map(toViewModel));
      setUnreadCount(Number(page.unread ?? 0));
      setLoadError('');
    } catch (err) {
      // QUIET FAILURE: the bell is chrome, not a feature that may take the shell down.
      console.debug('[notifications] feed unavailable:', err);
      setLoadError(err instanceof Error ? err.message : 'unavailable');
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), POLL_INTERVAL_MS);
    const onFocus = () => void refresh();
    window.addEventListener('focus', onFocus);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('focus', onFocus);
    };
  }, [refresh]);

  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(event.target as Node)) {
        setIsOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  const handleMarkAllRead = async () => {
    const snapshot = notifications;
    const snapshotCount = unreadCount;
    // Optimistic: the badge clears instantly, and rolls back if the server disagrees.
    setNotifications(snapshot.map((item) => ({ ...item, unread: false })));
    setUnreadCount(0);
    try {
      await notificationService.markAllRead();
    } catch (err) {
      setNotifications(snapshot);
      setUnreadCount(snapshotCount);
      toast.error(err instanceof Error ? err.message : 'Could not mark notifications as read.');
    }
  };

  const handleMarkRead = async (id: string) => {
    const snapshot = notifications;
    const snapshotCount = unreadCount;
    // Optimistic: the row dims and the badge decrements now, and both roll back if
    // the server refuses - the UI must not describe a state the store does not hold.
    setNotifications(snapshot.map((item) => (item.id === id ? { ...item, unread: false } : item)));
    setUnreadCount(Math.max(0, snapshotCount - 1));
    try {
      await notificationService.markRead(id);
    } catch (err) {
      setNotifications(snapshot);
      setUnreadCount(snapshotCount);
      toast.error(err instanceof Error ? err.message : 'Could not update the notification.');
    }
  };

  const handleDismiss = async (id: string) => {
    const snapshot = notifications;
    const snapshotCount = unreadCount;
    const removed = snapshot.find((item) => item.id === id);
    setNotifications(snapshot.filter((item) => item.id !== id));
    if (removed?.unread) setUnreadCount(Math.max(0, snapshotCount - 1));
    try {
      // Dismissal IS a read: there is no DELETE on the inbox (a notification is a
      // record that something happened, and erasing history would defeat the point).
      await notificationService.markRead(id);
    } catch (err) {
      setNotifications(snapshot);
      setUnreadCount(snapshotCount);
      toast.error(err instanceof Error ? err.message : 'Could not dismiss the notification.');
    }
  };

  const handleOpen = (item: AlertNotification) => {
    if (item.kind === 'drift_alert' && item.driftEventId) {
      setIsOpen(false);
      navigate(`/drift?event=${encodeURIComponent(item.driftEventId)}`);
      return;
    }
    // T8 — kanban t_f58e4b1d: commissioned proposals ring the bell too; the deep link
    // lands on the proposal row inside the unified workspace.
    if (item.kind === 'proposal_created' && item.proposalId) {
      setIsOpen(false);
      navigate(`/drift?proposal=${encodeURIComponent(item.proposalId)}`);
    }
  };

  return (
    <div className="relative" ref={dropdownRef}>
      <button
        onClick={() => setIsOpen(!isOpen)}
        data-testid="top-bar-notifications"
        aria-label={`View notifications, ${unreadCount} unread${loadError ? ', feed unavailable' : ''}`}
        className="relative p-2 rounded-lg text-gray-500 dark:text-slate-400 hover:text-gray-800 dark:hover:text-slate-200 hover:bg-gray-50 dark:hover:bg-slate-700 border border-transparent hover:border-gray-200 dark:hover:border-slate-600 transition min-h-[44px] min-w-[44px] sm:min-h-0 sm:min-w-0"
      >
        <Bell className="h-5 w-5" />
        {unreadCount > 0 && (
          <span
            data-testid="notifications-unread-count"
            className="absolute top-1.5 right-1.5 h-4 w-4 rounded-full bg-red-500 text-xs text-white flex items-center justify-center font-bold ring-2 ring-white dark:ring-slate-900"
          >
            {unreadCount}
          </span>
        )}
        {loadError && unreadCount === 0 && (
          <span
            aria-hidden="true"
            title="Notification feed unavailable"
            data-testid="notifications-feed-error"
            className="absolute top-1.5 right-1.5 h-2 w-2 rounded-full bg-amber-400 ring-2 ring-white dark:ring-slate-900"
          />
        )}
      </button>

      {isOpen && (
        <div
          className="absolute right-0 mt-2 w-80 rounded-xl border border-gray-150 dark:border-slate-700 bg-white dark:bg-slate-800 shadow-xl z-55 overflow-hidden py-1 animate-in fade-in slide-in-from-top-2 duration-200"
          role="menu"
        >
          <div className="flex items-center justify-between px-4 py-2.5 border-b border-gray-100 dark:border-slate-700 bg-gray-50/50 dark:bg-slate-700/30">
            <span className="text-sm font-semibold text-gray-700 dark:text-slate-200">Notifications</span>
            {unreadCount > 0 && (
              <button
                onClick={handleMarkAllRead}
                data-testid="notifications-mark-all"
                className="min-h-[44px] text-xs font-semibold text-brand-primary hover:text-brand-primary/80 flex items-center gap-1 transition sm:min-h-0"
              >
                <Check className="h-3.5 w-3.5" />
                Mark all read
              </button>
            )}
          </div>

          <div className="max-h-72 overflow-y-auto divide-y divide-gray-50 dark:divide-slate-700">
            {loadError && (
              <div className="py-6 px-4 text-center text-xs text-gray-500 dark:text-slate-400" data-testid="notifications-error">
                Notifications are unavailable right now ({loadError}).
              </div>
            )}

            {notifications.map((item) => (
              <div
                key={item.id}
                data-testid={`notification-row-${item.id}`}
                onClick={() => handleOpen(item)}
                className={`p-3 transition-colors relative flex items-start gap-3 hover:bg-gray-50/80 dark:hover:bg-slate-700/50 ${
                  item.unread ? 'bg-brand-primary/5' : ''
                } ${(item.kind === 'drift_alert' && item.driftEventId) || (item.kind === 'proposal_created' && item.proposalId) ? 'cursor-pointer' : ''}`}
              >
                <span
                  className={`h-2.5 w-2.5 rounded-full mt-1.5 flex-shrink-0 transition-opacity ${
                    item.unread ? 'bg-brand-primary' : 'opacity-0'
                  }`}
                />

                <div className="flex-1">
                  <div className="flex items-center justify-between gap-1">
                    <span className="text-xs font-bold text-gray-800 dark:text-slate-100 line-clamp-1">{item.title}</span>
                    <span className="text-xs text-gray-400 dark:text-slate-500 whitespace-nowrap">{item.time}</span>
                  </div>
                  <p className="text-xs text-gray-500 dark:text-slate-400 mt-0.5 leading-relaxed">{item.message}</p>

                  <div className="flex gap-3 mt-2">
                    {item.unread ? (
                      <button
                        onClick={(mouseEvent) => {
                          mouseEvent.stopPropagation();
                          void handleMarkRead(item.id);
                        }}
                        data-testid={`notification-mark-read-${item.id}`}
                        className="text-xs text-gray-400 dark:text-slate-500 hover:text-gray-600 dark:hover:text-slate-300 transition font-medium"
                      >
                        Mark Read
                      </button>
                    ) : (
                      // NO "Mark Unread": the server records `read_at` once and offers
                      // no inverse, so a toggle would be a lie the next poll corrects.
                      // Read rows simply stop offering the action.
                      <span className="text-xs text-gray-300 dark:text-slate-600 font-medium">Read</span>
                    )}
                    <button
                      onClick={(mouseEvent) => {
                        mouseEvent.stopPropagation();
                        void handleDismiss(item.id);
                      }}
                      data-testid={`notification-dismiss-${item.id}`}
                      className="text-xs text-red-400 hover:text-red-600 transition font-medium flex items-center gap-0.5"
                    >
                      <Trash className="h-2.5 w-2.5" /> Dismiss
                    </button>
                  </div>
                </div>
              </div>
            ))}

            {notifications.length === 0 && !loadError && (
              <div className="py-8 text-center text-gray-400 dark:text-slate-500 italic text-xs">
                No notifications to display
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};

export default NotificationBell;
