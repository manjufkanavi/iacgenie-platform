// SPDX-License-Identifier: MPL-2.0
/**
 * Drift Inbox (EVOLUTION-PLAN F2.8) — the human end of the drift lane.
 *
 * `routers/drift.py` already answers every question this screen asks; what was
 * missing was a SCREEN. Three states are deliberately DIFFERENT pictures: loading,
 * errored, and genuinely empty. A broken query that rendered as "nothing drifted"
 * would teach operators to distrust a detector that is working perfectly.
 *
 * STRUCTURE
 * ---------
 * - Filter bar: every predicate is sent to the SERVER (the backend implements them
 *   all) rather than narrowing a loaded page client-side, so paging through a year
 *   of drift does not require downloading a year of drift.
 * - Rows: severity badge, action, mono address (italic "aggregate" when NULL —
 *   absence means "we know something differed and could not say what"), source,
 *   localized detection time, and a status pill rendered from `effective_status`
 *   (a snooze expires by arithmetic on the server; trusting stored `status` shows
 *   stale triangles).
 * - Slide-over detail: meta grid, attribute-diff table feeding
 *   `pipeline/MonacoDiffPreview` (REUSED, not rebuilt — Monaco is already loaded
 *   app-wide), triage verbs, and the "Propose AI fix" CTA that commissions a
 *   remediation draft citing this event.
 * - Header: "Run scan" queues a probe; "Alert channels" opens the settings panel.
 *
 * Deep link: `/drift-inbox?event=<id>` auto-opens that event — how the
 * notification bell lands an operator on the finding it announced.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import toast from 'react-hot-toast';
import { BellRing, CalendarClock, RefreshCw, Radar, X } from 'lucide-react';
import { motion } from 'framer-motion'; // P2-1 — shared-element row → detail morph

import Card from '../ui/Card';
import Button from '../ui/Button';
import Select from '../ui/Select';
import Badge from '../ui/Badge';
import { Skeleton } from '../ui/Skeleton';
// Lazy-loaded: monaco diff editor is heavy; only needed when a drift row is opened.
const MonacoDiffPreview = React.lazy(() => import('../pipeline/MonacoDiffPreview'));
import DriftAlertChannelsPanel from '../components/DriftAlertChannelsPanel';
import MonitoringSchedulesPanel from '../components/MonitoringSchedulesPanel';
import ShadowInfraSection from '../components/ShadowInfraSection';
import DriftTrendsSection from '../components/DriftTrendsSection';
import { useProjectStore } from '../store/useProjectStore';
import { useAppStore } from '../store/useAppStore';
import { driftService, proposeRemediationForDrift } from '../services/driftService';
import type { DriftAttributeDiff, DriftEvent, DriftEventFilters } from '../services/driftService';

/**
 * P2-1 — one spring drives every shared-element morph on this page so the
 * list-row → detail-panel handoff feels like a single object moving, not two
 * elements swapping.
 */
export const DRIFT_SHARED_SPRING = { type: 'spring', stiffness: 300, damping: 30 } as const;

/** Severity ranks, hottest first — mirrors services/drift/events.SEVERITY_LEVELS. */
const SEVERITIES = ['critical', 'high', 'medium', 'low'] as const;

/** Closed triage vocabulary (mirrors routers/drift.py EVENT_STATUSES). */
const STATUSES = ['open', 'acknowledged', 'snoozed', 'resolved'] as const;

const SOURCES = [
  { value: '', label: 'Any source' },
  { value: 'tofu', label: 'OpenTofu' },
  { value: 'chef', label: 'Chef' },
  { value: 'puppet', label: 'Puppet' },
  { value: 'ansible', label: 'Ansible' },
  { value: 'cm', label: 'Other CM' },
] as const;

const PAGE_SIZES = [25, 50] as const;

/** Snooze presets (hours) + the bounds the server enforces (0.25 – 720). */
const SNOOZE_PRESETS = [4, 24, 72] as const;
const MIN_SNOOZE_HOURS = 0.25;
const MAX_SNOOZE_HOURS = 720;

/** Debounce for the address search: typing must not fire a query per keystroke. */
const SEARCH_DEBOUNCE_MS = 300;

type LoadState = 'loading' | 'ready' | 'error';

const severityBadgeVariant = (severity: string): 'danger' | 'warning' | 'info' | 'neutral' => {
  switch (severity) {
    case 'critical':
      return 'danger';
    case 'high':
      return 'warning';
    case 'medium':
      return 'info';
    default:
      return 'neutral';
  }
};

const localizeMoment = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  return moment.toLocaleString();
};

/** Colored dot / heat-strip segment per severity — mirrors the badge vocabulary. */
const severityColorClass = (severity: string): string => {
  switch (severity) {
    case 'critical':
      return 'bg-red-500';
    case 'high':
      return 'bg-orange-500';
    case 'medium':
      return 'bg-yellow-500';
    default:
      return 'bg-slate-400';
  }
};

/** Relative age ('3h ago') — scannable next to the absolute timestamp. */
const formatAge = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  const minutes = Math.max(0, Math.floor((Date.now() - moment.getTime()) / 60000));
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
};

/**
 * The Tailwind `xl:` breakpoint expressed in JS, because the DETAIL PANE ITSELF
 * changes shape at xl (slide-over below, inline column above) — CSS classes
 * alone would mount BOTH shapes. matchMedia is GUARDED: bare jsdom has no
 * matchMedia, and inventing a wide screen there would render a phantom second
 * detail pane. Absent matchMedia ⇒ behave like 'below xl'.
 */
const XL_MIN_WIDTH_PX = 1280;
const useIsWideScreen = (): boolean => {
  const [isWide, setIsWide] = useState(false);
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mediaQuery = window.matchMedia(`(min-width: ${XL_MIN_WIDTH_PX}px)`);
    setIsWide(mediaQuery.matches);
    const onChange = (mediaEvent: MediaQueryListEvent) => setIsWide(mediaEvent.matches);
    if (typeof mediaQuery.addEventListener === 'function') {
      mediaQuery.addEventListener('change', onChange);
      return () => mediaQuery.removeEventListener('change', onChange);
    }
    mediaQuery.addListener(onChange);
    return () => mediaQuery.removeListener(onChange);
  }, []);
  return isWide;
};

const DriftInboxPage: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();

  // --- filters (all SERVER-side) -------------------------------------------
  const currentProjectId = useProjectStore((state) => state.currentProjectId);
  const [severities, setSeverities] = useState<string[]>([]);
  const [statuses, setStatuses] = useState<string[]>([]);
  const [source, setSource] = useState<string>('');
  const [addressTerm, setAddressTerm] = useState<string>('');
  const [debouncedAddress, setDebouncedAddress] = useState<string>('');
  const [pageSize, setPageSize] = useState<number>(PAGE_SIZES[0]);
  const [page, setPage] = useState<number>(1);

  // The events query is scoped by the ACTIVE PROJECT via `project_id` (see the
  // filters memo below). This box stays a MANUAL sandbox-name override: the
  // backend's `workspace_id` is a SANDBOX NAME (e.g. '0335d2c1da49'), never a
  // project id — seeding it from currentProjectId sent a UUID under a name
  // predicate and matched zero rows (kanban t_e9c35496). Deliberately not
  // re-synced when the project changes: typing must not be overwritten.
  const [workspaceId, setWorkspaceId] = useState<string>('');

  // Address search is debounced; every other filter refetches immediately.
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedAddress(addressTerm.trim()), SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [addressTerm]);

  const [events, setEvents] = useState<DriftEvent[]>([]);
  const [total, setTotal] = useState<number>(0);
  const [loadState, setLoadState] = useState<LoadState>('loading');
  const [loadError, setLoadError] = useState<string>('');
  const [reloadNonce, setReloadNonce] = useState(0);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [channelsOpen, setChannelsOpen] = useState(false);
  const [scheduleOpen, setScheduleOpen] = useState(false);
  const [scanning, setScanning] = useState(false);

  // --- master-detail / keyboard navigation -----------------------------------
  /** At xl+ the detail lives BESIDE the list; below xl it is a slide-over. */
  const isWideScreen = useIsWideScreen();
  /** Row highlighted by j/k — the cursor, not necessarily the open detail. */
  const [cursorId, setCursorId] = useState<string | null>(null);
  /** Set when triage exhausts every open event: an honest 'all clear'. */
  const [inboxCleared, setInboxCleared] = useState(false);
  const [bulkSnoozing, setBulkSnoozing] = useState(false);

  // Backend ANDs `project_id` and `workspace_id` when both are present
  // (routers/drift.py:_build_where), so an operator who types a sandbox name
  // narrows WITHIN the active project; no project + no sandbox = unscoped (the
  // existing broad behavior). `currentProjectId` must be a dep or the query
  // keeps scoping to the PREVIOUS project after a switch.
  const filters = useMemo<DriftEventFilters>(
    () => ({
      project_id: currentProjectId || undefined,
      workspace_id: workspaceId.trim() || undefined,
      source: source || undefined,
      severity: severities.length ? severities : undefined,
      status: statuses.length ? statuses : undefined,
      resource_address: debouncedAddress || undefined,
      limit: pageSize,
      offset: (page - 1) * pageSize,
    }),
    [currentProjectId, workspaceId, source, severities, statuses, debouncedAddress, pageSize, page],
  );

  const loadEvents = useCallback(async () => {
    setLoadState('loading');
    setLoadError('');
    try {
      const payload = await driftService.listEvents(filters);
      setEvents(Array.isArray(payload?.items) ? payload.items : []);
      setTotal(Number(payload?.total ?? 0));
      setLoadState('ready');
    } catch (err) {
      const message = err instanceof Error ? err.message : 'unknown error';
      setLoadError(message);
      setEvents([]);
      setTotal(0);
      setLoadState('error');
    }
  }, [filters]);

  useEffect(() => {
    void loadEvents();
  }, [loadEvents, reloadNonce]);

  // Reset to the first page whenever a filter changes, or page 7 of the OLD filter
  // would render as an inexplicably empty page of the new one.
  useEffect(() => {
    setPage(1);
  }, [currentProjectId, workspaceId, source, severities, statuses, debouncedAddress, pageSize]);

  const selected = useMemo(
    () => events.find((event) => event.id === selectedId) ?? null,
    [events, selectedId],
  );

  /** Severity distribution over the LOADED page — feeds the header heat strip. */
  const severityCounts = useMemo(() => {
    const counts: Record<string, number> = { critical: 0, high: 0, medium: 0, low: 0 };
    for (const event of events) {
      if (Object.prototype.hasOwnProperty.call(counts, event.severity)) {
        counts[event.severity] += 1;
      }
    }
    return counts;
  }, [events]);

  /** Low-severity events the bulk action would touch (settled/snoozed ones are skipped — re-snoozing would silently reset a timer somebody set on purpose). */
  const lowUnresolved = useMemo(
    () =>
      events.filter(
        (event) =>
          event.severity === 'low' &&
          event.effective_status !== 'resolved' &&
          event.effective_status !== 'snoozed',
      ),
    [events],
  );

  // Deep link (?event=<id>) — the bell's arrival point. The announced event may not
  // be on the current page, so it is fetched by id when it is not among them.
  useEffect(() => {
    const requested = searchParams.get('event');
    if (!requested) return;
    setSelectedId(requested);
    if (events.some((event) => event.id === requested)) return;
    let cancelled = false;
    driftService
      .getEvent(requested)
      .then((event) => {
        if (!cancelled) setEvents((previous) => [event, ...previous.filter((row) => row.id !== event.id)]);
      })
      .catch((err) => {
        console.debug('[drift-inbox] deep-linked event could not be loaded:', err);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams]);

  // Keep the j/k cursor meaningful: fall back to the selection, then the first row.
  useEffect(() => {
    if (cursorId && events.some((row) => row.id === cursorId)) return;
    setCursorId(selectedId ?? events[0]?.id ?? null);
  }, [events, selectedId, cursorId]);

  // Scroll the cursor row into view (guarded: bare jsdom lacks scrollIntoView).
  useEffect(() => {
    if (!cursorId) return;
    const node = document.querySelector(`[data-testid="drift-row-${cursorId}"]`);
    if (node && typeof (node as HTMLElement).scrollIntoView === 'function') {
      (node as HTMLElement).scrollIntoView({ block: 'nearest' });
    }
  }, [cursorId]);

  // KEYBOARD NAVIGATION: j/k move the cursor, Enter opens, Escape closes.
  // Typing in a field must NEVER be hijacked — inputs keep their letters.
  useEffect(() => {
    const onKeyDown = (keyboardEvent: KeyboardEvent) => {
      const target = keyboardEvent.target as HTMLElement | null;
      if (target) {
        const tag = target.tagName;
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable) return;
      }
      if (keyboardEvent.metaKey || keyboardEvent.ctrlKey || keyboardEvent.altKey) return;
      if (keyboardEvent.key === 'j' || keyboardEvent.key === 'k') {
        if (events.length === 0) return;
        keyboardEvent.preventDefault();
        setCursorId((previous) => {
          const currentIndex = previous ? events.findIndex((row) => row.id === previous) : -1;
          const delta = keyboardEvent.key === 'j' ? 1 : -1;
          const nextIndex = Math.min(events.length - 1, Math.max(0, currentIndex + delta));
          return events[nextIndex]?.id ?? previous;
        });
      } else if (keyboardEvent.key === 'Enter') {
        if (cursorId) selectEvent(cursorId);
      } else if (keyboardEvent.key === 'Escape') {
        closeDetail();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [events, cursorId, searchParams]);

  const closeDetail = () => {
    setSelectedId(null);
    if (searchParams.get('event')) {
      const next = new URLSearchParams(searchParams);
      next.delete('event');
      setSearchParams(next, { replace: true });
    }
  };

  /** Selection resets the 'all clear' banner and drags the keyboard cursor along. */
  const selectEvent = (eventId: string) => {
    setInboxCleared(false);
    setSelectedId(eventId);
    setCursorId(eventId);
  };

  /**
   * AUTO-ADVANCE after a successful triage: jump to the NEXT event still 'open'
   * (forward first, then wrap). When none remain, say so honestly instead of
   * leaving the operator staring at a dead panel.
   */
  const advanceAfterTriage = (triagedId: string) => {
    const currentIndex = events.findIndex((row) => row.id === triagedId);
    const ordered = [...events.slice(currentIndex + 1), ...events.slice(0, Math.max(currentIndex, 0))];
    const next = ordered.find((row) => row.effective_status === 'open');
    if (next) {
      setInboxCleared(false);
      setSelectedId(next.id);
      setCursorId(next.id);
    } else {
      closeDetail();
      setInboxCleared(true);
    }
  };

  const patchEvent = (updated: DriftEvent) => {
    setEvents((previous) => previous.map((row) => (row.id === updated.id ? updated : row)));
  };

  /** Shared triage plumbing: call, toast, patch, and honour the 409 refusal. */
  const triage = async (
    label: string,
    action: () => Promise<DriftEvent>,
    eventId: string,
  ): Promise<boolean> => {
    try {
      const updated = await action();
      patchEvent(updated);
      toast.success(`${label} — event ${eventId.slice(0, 8)} is now '${updated.effective_status}'.`);
      // AUTO-ADVANCE: the triaged event is settled; move the operator onward.
      advanceAfterTriage(eventId);
      return true;
    } catch (err) {
      const message = err instanceof Error ? err.message : 'unknown error';
      // 409 DRIFT_EVENT_ALREADY_RESOLVED: somebody else settled it while we looked.
      if (/already/i.test(message) || /resolved/i.test(message)) {
        toast.error(`That event is already resolved — refreshing the inbox.`);
        void loadEvents();
      } else {
        toast.error(message);
      }
      return false;
    }
  };

  const handleAck = (event: DriftEvent) =>
    triage('Acknowledged', () => driftService.ackEvent(event.id), event.id);

  const handleSnooze = (event: DriftEvent, hours: number) =>
    triage(`Snoozed ${hours}h`, () => driftService.snoozeEvent(event.id, hours), event.id);

  const handleResolve = (event: DriftEvent, note: string) =>
    triage('Resolved', () => driftService.resolveEvent(event.id, note), event.id);

  /** BULK ACTION: snooze every low-severity unresolved event in ONE gesture. */
  const handleSnoozeAllLow = async () => {
    if (lowUnresolved.length === 0) {
      toast.error('No low-severity events to snooze.');
      return;
    }
    const confirmed = window.confirm(
      `Snooze all ${lowUnresolved.length} low-severity event(s) for ${SNOOZE_PRESETS[1]} hours?`,
    );
    if (!confirmed) return;
    setBulkSnoozing(true);
    let succeeded = 0;
    let failed = 0;
    for (const event of lowUnresolved) {
      try {
        patchEvent(await driftService.snoozeEvent(event.id, SNOOZE_PRESETS[1]));
        succeeded += 1;
      } catch {
        failed += 1;
      }
    }
    setBulkSnoozing(false);
    if (succeeded > 0) {
      toast.success(`Snoozed ${succeeded} low-severity event(s) for ${SNOOZE_PRESETS[1]}h.`);
    }
    if (failed > 0) {
      toast.error(`${failed} event(s) could not be snoozed.`);
    }
  };

  const handleRunScan = async () => {
    const target = workspaceId.trim();
    if (!target) {
      toast.error('Enter a Workspace ID first — a scan with no subject is a wasted round trip.');
      return;
    }
    setScanning(true);
    try {
      const result = await driftService.triggerScan({ workspace_id: target });
      toast.success(`Scan queued (${result.enqueued}) on the '${result.queue}' queue.`);
      window.setTimeout(() => setReloadNonce((nonce) => nonce + 1), 1500);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not queue the drift scan.');
    } finally {
      setScanning(false);
    }
  };

  const toggleSeverity = (severity: string) =>
    setSeverities((previous) =>
      previous.includes(severity) ? previous.filter((item) => item !== severity) : [...previous, severity],
    );

  const toggleStatus = (status: string) =>
    setStatuses((previous) =>
      previous.includes(status) ? previous.filter((item) => item !== status) : [...previous, status],
    );

  const hasActiveFilters =
    Boolean(workspaceId.trim()) ||
    severities.length > 0 ||
    statuses.length > 0 ||
    Boolean(source) ||
    Boolean(addressTerm.trim());

  const clearFilters = () => {
    setWorkspaceId('');
    setSeverities([]);
    setStatuses([]);
    setSource('');
    setAddressTerm('');
  };

  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  return (
    <div className="space-y-6" data-testid="drift-inbox-page">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold text-slate-900 dark:text-slate-50">Drift</h1>
          <p className="mt-1 text-slate-600 dark:text-slate-300">
            What the fleet actually looks like versus what the code says it should.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="secondary"
            size="sm"
            data-testid="drift-snooze-all-low"
            isLoading={bulkSnoozing}
            disabled={lowUnresolved.length === 0}
            title={
              lowUnresolved.length === 0
                ? 'No low-severity events waiting.'
                : `Snooze ${lowUnresolved.length} low-severity event(s) for ${SNOOZE_PRESETS[1]}h`
            }
            onClick={() => void handleSnoozeAllLow()}
          >
            Snooze all low
          </Button>
          <Button
            variant="secondary"
            size="sm"
            data-testid="drift-run-scan"
            isLoading={scanning}
            onClick={handleRunScan}
          >
            <RefreshCw className="mr-2 h-4 w-4" />
            Run scan
          </Button>
          <Button
            variant="secondary"
            size="sm"
            data-testid="drift-alert-channels"
            onClick={() => setChannelsOpen(true)}
          >
            <BellRing className="mr-2 h-4 w-4" />
            Alert channels
          </Button>
          <Button
            variant="secondary"
            size="sm"
            data-testid="drift-monitoring-schedule"
            onClick={() => setScheduleOpen(true)}
          >
            <CalendarClock className="mr-2 h-4 w-4" />
            Monitoring schedule
          </Button>
        </div>
      </div>

      {/* SEVERITY HEAT STRIP — an instant read of inbox health: segments are
          proportional to the loaded page's severity counts. */}
      <div className="space-y-1.5" data-testid="drift-severity-heat-strip">
        <div className="flex h-2 w-full rounded-full overflow-hidden bg-slate-200 dark:bg-slate-700">
          {SEVERITIES.map((severity) =>
            severityCounts[severity] > 0 ? (
              <div
                key={severity}
                data-testid={`drift-heat-segment-${severity}`}
                className={severityColorClass(severity)}
                style={{ width: `${(severityCounts[severity] / Math.max(1, events.length)) * 100}%` }}
              />
            ) : null,
          )}
        </div>
        <div className="flex flex-wrap gap-3">
          {SEVERITIES.map((severity) => (
            <span
              key={severity}
              data-testid={`drift-heat-legend-${severity}`}
              className="inline-flex items-center gap-1.5 text-xs capitalize text-slate-500 dark:text-slate-400"
            >
              <span aria-hidden="true" className={`h-2 w-2 rounded-full ${severityColorClass(severity)}`} />
              {severity}: {severityCounts[severity]}
            </span>
          ))}
        </div>
      </div>

      {/* The honest 'all clear' after triage exhausts the open queue. */}
      {inboxCleared && (
        <div
          className="rounded-lg border border-emerald-300 bg-emerald-50 px-4 py-3 text-sm font-medium text-emerald-700 dark:border-emerald-700 dark:bg-emerald-900/30 dark:text-emerald-300"
          role="status"
          data-testid="drift-inbox-cleared"
        >
          ✓ Inbox triaged — no open events remain under these filters.
        </div>
      )}

      {/* MASTER–DETAIL SPLIT at xl+: list LEFT (xl:w-96), detail RIGHT. Below
          xl the grid collapses to one column and the slide-over owns detail. */}
      <div className="grid gap-6 xl:grid-cols-[auto_1fr] items-start">
        {/* Filters — every predicate goes to the SERVER */}
        <Card padding="none" className="xl:w-96" data-testid="drift-filter-card">
        <div className="p-4 border-b border-slate-200 dark:border-slate-600 space-y-4">
          <div className="flex flex-wrap gap-4 items-end">
            <div className="flex-1 min-w-[200px]">
              <label
                htmlFor="drift-workspace"
                className="block text-sm font-medium text-slate-700 dark:text-slate-300 mb-1.5"
              >
                Workspace ID
              </label>
              <input
                id="drift-workspace"
                data-testid="drift-workspace-input"
                value={workspaceId}
                onChange={(event) => setWorkspaceId(event.target.value)}
                placeholder="sandbox name (e.g. prod-network)"
                className="w-full bg-white border border-slate-300 rounded-lg py-2 px-3 text-slate-900 dark:text-slate-50 dark:bg-slate-800 dark:border-slate-600 focus:outline-none focus:ring-2 focus:ring-brand-primary sm:text-sm"
              />
            </div>

            <div className="flex-1 min-w-[200px]">
              <label
                htmlFor="drift-address"
                className="block text-sm font-medium text-slate-700 dark:text-slate-300 mb-1.5"
              >
                Resource address
              </label>
              <input
                id="drift-address"
                data-testid="drift-address-input"
                value={addressTerm}
                onChange={(event) => setAddressTerm(event.target.value)}
                placeholder="substring match, e.g. aws_instance"
                className="w-full bg-white border border-slate-300 rounded-lg py-2 px-3 text-slate-900 dark:text-slate-50 dark:bg-slate-800 dark:border-slate-600 focus:outline-none focus:ring-2 focus:ring-brand-primary sm:text-sm"
              />
            </div>

            <div className="min-w-[160px]">
              <Select
                label="Source"
                data-testid="drift-source-select"
                value={source}
                onChange={(event) => setSource(event.target.value)}
              >
                {SOURCES.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </Select>
            </div>
          </div>

          {/* Severity chips */}
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
              Severity
            </span>
            {SEVERITIES.map((severity) => (
              <button
                key={severity}
                type="button"
                aria-pressed={severities.includes(severity)}
                data-testid={`drift-severity-${severity}`}
                onClick={() => toggleSeverity(severity)}
                className={`px-3 py-1 rounded-full text-xs font-semibold capitalize border transition max-md:min-h-[44px] max-md:px-3 max-md:py-2 {
                  severities.includes(severity)
                    ? 'bg-brand-primary text-white border-brand-primary'
                    : 'bg-white text-slate-600 border-slate-300 hover:bg-slate-50 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-600'
                }`}
              >
                {severity}
              </button>
            ))}
          </div>

          {/* Status chips */}
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
              Status
            </span>
            {STATUSES.map((status) => (
              <button
                key={status}
                type="button"
                aria-pressed={statuses.includes(status)}
                data-testid={`drift-status-${status}`}
                onClick={() => toggleStatus(status)}
                className={`px-3 py-1 rounded-full text-xs font-semibold capitalize border transition max-md:min-h-[44px] max-md:px-3 max-md:py-2 {
                  statuses.includes(status)
                    ? 'bg-brand-primary text-white border-brand-primary'
                    : 'bg-white text-slate-600 border-slate-300 hover:bg-slate-50 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-600'
                }`}
              >
                {status}
              </button>
            ))}

            {hasActiveFilters && (
              <Button
                variant="ghost"
                size="sm"
                data-testid="drift-clear-filters"
                onClick={clearFilters}
                className="ml-auto"
              >
                <X className="mr-1 h-3.5 w-3.5" />
                Clear filters
              </Button>
            )}
          </div>
        </div>

        {/* LOADING / ERROR / EMPTY / ROWS are four different pictures */}
        <div className="divide-y divide-slate-200 dark:divide-slate-600">
          {loadState === 'loading' ? (
            <div
              className="p-6 space-y-4"
              data-testid="drift-loading-state"
              role="status"
              aria-live="polite"
            >
              <span className="sr-only">Loading drift events</span>
              {[0, 1, 2].map((row) => (
                <div key={row} className="flex items-center gap-3">
                  <Skeleton className="h-6 w-24 rounded-full" />
                  <Skeleton className="h-4 flex-1" />
                  <Skeleton className="h-4 w-28" />
                </div>
              ))}
            </div>
          ) : loadState === 'error' ? (
            <div className="p-8 text-center space-y-3" data-testid="drift-error-state" role="alert">
              <p className="text-sm font-semibold text-red-600 dark:text-red-400">
                Couldn&apos;t load the drift inbox ({loadError}).
              </p>
              <p className="text-sm text-slate-500 dark:text-slate-400">
                Whether anything drifted is UNKNOWN right now — that is not the same as &ldquo;nothing
                drifted&rdquo;.
              </p>
              <Button
                variant="secondary"
                size="sm"
                data-testid="drift-retry-button"
                onClick={() => setReloadNonce((nonce) => nonce + 1)}
              >
                Retry
              </Button>
            </div>
          ) : events.length === 0 ? (
            <div className="p-12 text-center space-y-3" data-testid="drift-empty-state">
              <Radar className="mx-auto h-8 w-8 text-slate-400" />
              <p className="text-base font-semibold text-slate-700 dark:text-slate-300">
                No drift events match these filters
              </p>
              <p className="text-sm text-slate-500 dark:text-slate-400">
                Either the fleet matches the code, or nothing has been scanned yet.
              </p>
            </div>
          ) : (
            events.map((event) => (
              <motion.button
                key={event.id}
                // P2-1 — shared element: the row and its detail panel share this
                // id, so selecting an event morphs one surface into the other.
                layoutId={`drift-event-${event.id}`}
                transition={DRIFT_SHARED_SPRING}
                type="button"
                data-testid={`drift-row-${event.id}`}
                aria-current={cursorId === event.id ? 'true' : undefined}
                onClick={() => selectEvent(event.id)}
                className={`w-full text-left p-4 flex flex-wrap items-center gap-3 hover:bg-slate-50 dark:hover:bg-slate-700/50 transition-colors ${
                  cursorId === event.id ? 'bg-slate-50 dark:bg-slate-700/40 ring-2 ring-inset ring-brand-primary/60' : ''
                }`}
              >
                <span
                  aria-hidden="true"
                  data-testid={`drift-row-dot-${event.id}`}
                  className={`h-2.5 w-2.5 shrink-0 rounded-full ${severityColorClass(event.severity)}`}
                />
                <Badge variant={severityBadgeVariant(event.severity)}>
                  <span data-testid={`drift-row-severity-${event.id}`}>{event.severity}</span>
                </Badge>
                <span className="text-sm font-semibold text-slate-900 dark:text-slate-50 w-24">
                  {event.action ?? '—'}
                </span>
                {event.resource_address ? (
                  <span
                    className="font-mono text-xs text-slate-700 dark:text-slate-200 flex-1 truncate"
                    data-testid={`drift-row-address-${event.id}`}
                  >
                    {event.resource_address}
                  </span>
                ) : (
                  <span
                    className="italic text-xs text-slate-500 dark:text-slate-400 flex-1"
                    data-testid={`drift-row-aggregate-${event.id}`}
                  >
                    aggregate (unattributed)
                  </span>
                )}
                <span className="text-xs text-slate-500 dark:text-slate-400">{event.source}</span>
                <span className="text-xs text-slate-500 dark:text-slate-400">
                  {localizeMoment(event.detected_at)}
                </span>
                <span
                  className="text-xs text-slate-400 dark:text-slate-500"
                  data-testid={`drift-row-age-${event.id}`}
                >
                  {formatAge(event.detected_at)}
                </span>
                {/* BADGE THE EFFECTIVE STATUS: a snooze expires by arithmetic. */}
                <span
                  className="px-2 py-0.5 rounded-full text-xs font-semibold capitalize bg-slate-100 text-slate-700 border border-slate-200 dark:bg-slate-700 dark:text-slate-200 dark:border-slate-600"
                  data-testid={`drift-row-status-${event.id}`}
                >
                  {event.effective_status}
                </span>
                {event.advisory_only && (
                  <span
                    className="px-2 py-0.5 rounded-full text-xs font-semibold bg-amber-100 text-amber-800 border border-amber-200"
                    data-testid={`drift-row-advisory-${event.id}`}
                  >
                    simulated
                  </span>
                )}
              </motion.button>
            ))
          )}
        </div>

        {/* Pagination — server-owned totals */}
        {loadState === 'ready' && total > 0 && (
          <div
            className="px-4 py-3 border-t border-slate-200 dark:border-slate-600 flex flex-wrap items-center justify-between gap-3"
            data-testid="drift-pagination"
          >
            <div className="flex items-center gap-2 text-sm text-slate-600 dark:text-slate-300">
              <label htmlFor="drift-page-size">Per page</label>
              <select
                id="drift-page-size"
                data-testid="drift-page-size"
                value={pageSize}
                onChange={(event) => setPageSize(Number(event.target.value))}
                className="bg-white border border-slate-300 rounded-md py-1 px-2 text-sm dark:bg-slate-800 dark:border-slate-600"
              >
                {PAGE_SIZES.map((size) => (
                  <option key={size} value={size}>
                    {size}
                  </option>
                ))}
              </select>
              <span data-testid="drift-total-count">{total} event(s)</span>
            </div>
            <div className="flex items-center gap-2">
              <Button
                variant="secondary"
                size="sm"
                data-testid="drift-prev-page"
                disabled={page <= 1}
                onClick={() => setPage((current) => Math.max(1, current - 1))}
              >
                Previous
              </Button>
              <span className="text-sm text-slate-600 dark:text-slate-300" data-testid="drift-page-indicator">
                Page {page} of {totalPages}
              </span>
              <Button
                variant="secondary"
                size="sm"
                data-testid="drift-next-page"
                disabled={page >= totalPages}
                onClick={() => setPage((current) => Math.min(totalPages, current + 1))}
              >
                Next
              </Button>
            </div>
          </div>
        )}
        </Card>

        {/* RIGHT COLUMN (xl+): inline detail beside the list. Below xl this
            column stays hidden and the slide-over carries the detail instead. */}
        <div className="hidden xl:block min-w-0" data-testid="drift-detail-column">
          {selected && isWideScreen ? (
            <DriftEventDetailPanel
              variant="inline"
              event={selected}
              onClose={closeDetail}
              onAck={handleAck}
              onSnooze={handleSnooze}
              onResolve={handleResolve}
            />
          ) : (
            <p
              className="p-6 text-sm text-slate-400 dark:text-slate-500"
              data-testid="drift-detail-placeholder"
            >
              Select an event (or press j / k, then Enter) to inspect its diff and triage it.
            </p>
          )}
        </div>
      </div>

      {/* TRENDS + SHADOW-INFRA sections — additive below the master–detail grid.
          Sections, not tabs: no wrapping of the grid above; each section owns
          its own fetch states (kanban t_9c9d8175). */}
      <DriftTrendsSection projectId={currentProjectId ?? undefined} />
      <ShadowInfraSection />

      {/* Below xl the detail remains a slide-over — one screen, one job. */}
      {selected && !isWideScreen && (
        <DriftEventDetailPanel
          variant="overlay"
          event={selected}
          onClose={closeDetail}
          onAck={handleAck}
          onSnooze={handleSnooze}
          onResolve={handleResolve}
        />
      )}

      {channelsOpen && (
        <DriftAlertChannelsPanel
          workspaceId={workspaceId.trim()}
          onClose={() => setChannelsOpen(false)}
        />
      )}

      {scheduleOpen && (
        <MonitoringSchedulesPanel
          projectId={currentProjectId ?? ''}
          onClose={() => setScheduleOpen(false)}
        />
      )}

      {/* Keyboard hints — a cheap affordance for a keyboard-first workflow. */}
      <p className="text-xs text-slate-400 dark:text-slate-500" data-testid="drift-keyboard-hint">
        j/k navigate, Enter select, Esc close
      </p>
    </div>
  );
};

// ---------------------------------------------------------------------------
// Detail slide-over
// ---------------------------------------------------------------------------

interface DriftEventDetailPanelProps {
  event: DriftEvent;
  /** 'overlay' = slide-over below xl; 'inline' = master-detail right column. */
  variant?: 'overlay' | 'inline';
  onClose: () => void;
  onAck: (event: DriftEvent) => Promise<boolean>;
  onSnooze: (event: DriftEvent, hours: number) => Promise<boolean>;
  onResolve: (event: DriftEvent, note: string) => Promise<boolean>;
}

const DriftEventDetailPanel: React.FC<DriftEventDetailPanelProps> = ({
  event,
  variant = 'overlay',
  onClose,
  onAck,
  onSnooze,
  onResolve,
}) => {
  const hasProjectEditAccess = useAppStore((state) => state.hasProjectEditAccess);
  const [busy, setBusy] = useState<string>('');
  const [snoozeHours, setSnoozeHours] = useState<number>(24);
  const [resolutionNote, setResolutionNote] = useState<string>('');
  const [selectedAttribute, setSelectedAttribute] = useState<string>('');
  const [proposalDrafted, setProposalDrafted] = useState(false);

  const diffs: DriftAttributeDiff[] = Array.isArray(event.attribute_diff) ? event.attribute_diff : [];
  const isAggregate = !event.resource_address || diffs.length === 0;
  const isDark =
    typeof document !== 'undefined' && document.documentElement.classList.contains('dark');

  const active = diffs.find((diff) => diff.attribute === selectedAttribute) ?? diffs[0] ?? null;

  const canEdit = event.project_id ? hasProjectEditAccess(event.project_id) : false;
  const resolved = event.effective_status === 'resolved';

  const run = async (key: string, action: () => Promise<boolean>) => {
    setBusy(key);
    try {
      await action();
    } finally {
      setBusy('');
    }
  };

  const handleSnoozeSubmit = () => {
    if (snoozeHours < MIN_SNOOZE_HOURS || snoozeHours > MAX_SNOOZE_HOURS) {
      toast.error(`Snooze must be between ${MIN_SNOOZE_HOURS} and ${MAX_SNOOZE_HOURS} hours.`);
      return;
    }
    void run('snooze', () => onSnooze(event, snoozeHours));
  };

  // T4 (kanban t_85105564) — after drafting, CLOSE THE LOOP: send the operator to
  // the Proposals Inbox where the draft can actually be found and decided. React
  // Router navigate() keeps it an SPA transition (LocationSyncer syncs the store).
  const navigate = useNavigate();

  const handlePropose = async () => {
    if (!event.project_id) return;
    setBusy('propose');
    try {
      await proposeRemediationForDrift({
        project_id: event.project_id,
        drift_event_id: event.id,
        trigger: `drift:${event.resource_address ?? 'aggregate'}`,
      });
      setProposalDrafted(true);
      toast.success('Remediation proposal drafted — opening the Proposals Inbox.');
      navigate('/proposals-inbox');
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not draft a remediation proposal.');
    } finally {
      setBusy('');
    }
  };

  // ONE body of content, TWO shapes: the same header/meta/diff/triage markup
  // rides in a fixed slide-over (below xl) or an inline pane (the xl+ column).
  const inner = (
    <motion.div
      // P2-1 — matches the originating row's layoutId (see the list above).
      layoutId={`drift-event-${event.id}`}
      transition={DRIFT_SHARED_SPRING}
      className={
        variant === 'inline'
          ? 'bg-white dark:bg-slate-900 overflow-y-auto xl:max-h-[calc(100vh-10rem)]'
          : 'fixed inset-y-0 right-0 w-full max-w-3xl bg-white dark:bg-slate-900 z-50 shadow-2xl overflow-y-auto'
      }
      data-testid={variant === 'inline' ? 'drift-detail-inline-panel' : 'drift-detail-panel'}
      onClick={variant === 'inline' ? undefined : (mouseEvent) => mouseEvent.stopPropagation()}
    >
        <div className="flex items-start justify-between p-4 border-b border-slate-200 dark:border-slate-700 sticky top-0 bg-white dark:bg-slate-900">
          <div>
            <h2
              className="text-lg font-bold text-slate-900 dark:text-slate-50 font-mono break-all"
              data-testid="drift-detail-title"
            >
              {event.resource_address ?? 'aggregate event'}
            </h2>
            <div className="flex items-center gap-2 mt-1">
              <Badge variant={severityBadgeVariant(event.severity)}>{event.severity}</Badge>
              <span
                className="px-2 py-0.5 rounded-full text-xs font-semibold capitalize bg-slate-100 text-slate-700 border border-slate-200 dark:bg-slate-700 dark:text-slate-200 dark:border-slate-600"
                data-testid="drift-detail-effective-status"
              >
                {event.effective_status}
              </span>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            data-testid="drift-detail-close"
            aria-label="Close drift event detail"
            className="p-2 rounded-full text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 focus:outline-none focus:ring-2 focus:ring-brand-primary"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <div className="p-6 space-y-6">
          {/* Meta grid */}
          <dl className="grid grid-cols-2 gap-3 text-sm" data-testid="drift-detail-meta">
            {[
              ['Workspace', event.workspace_id],
              ['Project', event.project_id ?? '—'],
              ['Scan', event.scan_id ?? '—'],
              ['Action', event.action ?? '—'],
              ['Source', event.source],
              ['Detected', localizeMoment(event.detected_at)],
            ].map(([label, value]) => (
              <div key={String(label)}>
                <dt className="text-xs uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  {label}
                </dt>
                <dd className="text-slate-900 dark:text-slate-100 break-all">{value}</dd>
              </div>
            ))}
          </dl>

          {event.advisory_only && (
            <p
              className="text-xs rounded-lg border border-amber-200 bg-amber-50 text-amber-800 px-3 py-2"
              data-testid="drift-detail-advisory-banner"
            >
              SIMULATED: this tool announced what it WOULD change rather than measuring a real system.
            </p>
          )}

          {/* Aggregate notice */}
          {isAggregate && (
            <p
              className="text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 text-slate-600 dark:text-slate-300 px-3 py-2"
              data-testid="drift-detail-aggregate-banner"
            >
              Aggregate event — no per-resource diff available. Re-run a scan to attribute it.
            </p>
          )}

          {/* Attribute diff table + Monaco preview (REUSED component) */}
          {!isAggregate && (
            <div className="space-y-3" data-testid="drift-detail-diff-table">
              <h3 className="text-sm font-semibold text-slate-700 dark:text-slate-300">
                Attribute differences
              </h3>
              <table className="w-full text-xs">
                <thead>
                  <tr className="text-left text-slate-500 dark:text-slate-400">
                    <th className="py-1 pr-2 font-semibold">Attribute</th>
                    <th className="py-1 pr-2 font-semibold">Before</th>
                    <th className="py-1 font-semibold">After</th>
                  </tr>
                </thead>
                <tbody>
                  {diffs.map((diff) => (
                    <tr
                      key={diff.attribute}
                      data-testid={`drift-diff-row-${diff.attribute}`}
                      className={`border-t border-slate-200 dark:border-slate-700 cursor-pointer ${
                        active?.attribute === diff.attribute ? 'bg-brand-primary/5' : ''
                      }`}
                      onClick={() => setSelectedAttribute(diff.attribute)}
                    >
                      <td className="py-1 pr-2 font-mono text-slate-800 dark:text-slate-200">
                        {diff.attribute}
                      </td>
                      <td className="py-1 pr-2 font-mono text-red-600 dark:text-red-400 break-all">
                        {JSON.stringify(diff.before)}
                      </td>
                      <td className="py-1 font-mono text-emerald-600 dark:text-emerald-400 break-all">
                        {JSON.stringify(diff.after)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>

              {active && (
                <React.Suspense fallback={<div className="h-[280px] flex items-center justify-center text-sm text-slate-500">Loading diff…</div>}>
                <MonacoDiffPreview
                  height="280px"
                  language="json"
                  theme={isDark ? 'iacgenieHclDark' : 'iacgenieHclLight'}
                  original={JSON.stringify(active.before, null, 2)}
                  modified={JSON.stringify(active.after, null, 2)}
                />
                </React.Suspense>
              )}
            </div>
          )}

          {/* Triage */}
          <div className="space-y-3" data-testid="drift-detail-triage">
            <h3 className="text-sm font-semibold text-slate-700 dark:text-slate-300">Triage</h3>
            <div className="flex flex-wrap gap-2">
              <Button
                variant="secondary"
                size="sm"
                data-testid="drift-ack-button"
                disabled={resolved || busy !== '' || event.effective_status === 'acknowledged'}
                onClick={() => void run('ack', () => onAck(event))}
              >
                Acknowledge
              </Button>
              {SNOOZE_PRESETS.map((preset) => (
                <Button
                  key={preset}
                  variant="ghost"
                  size="sm"
                  data-testid={`drift-snooze-${preset}`}
                  disabled={resolved || busy !== ''}
                  onClick={() => {
                    setSnoozeHours(preset);
                    void run(`snooze-${preset}`, () => onSnooze(event, preset));
                  }}
                >
                  Snooze {preset}h
                </Button>
              ))}
              <Button
                variant="danger"
                size="sm"
                data-testid="drift-resolve-button"
                disabled={resolved || busy !== ''}
                onClick={() => void run('resolve', () => onResolve(event, resolutionNote))}
              >
                Resolve
              </Button>
            </div>

            <div className="flex flex-wrap items-end gap-3">
              <div>
                <label
                  htmlFor="drift-snooze-hours"
                  className="block text-xs font-medium text-slate-600 dark:text-slate-400 mb-1"
                >
                  Custom snooze (hours)
                </label>
                <input
                  id="drift-snooze-hours"
                  data-testid="drift-snooze-hours"
                  type="number"
                  min={MIN_SNOOZE_HOURS}
                  max={MAX_SNOOZE_HOURS}
                  step="0.25"
                  value={snoozeHours}
                  onChange={(mouseEvent) => setSnoozeHours(Number(mouseEvent.target.value))}
                  className="w-32 bg-white border border-slate-300 rounded-md py-1.5 px-2 text-sm dark:bg-slate-800 dark:border-slate-600"
                />
              </div>
              <Button
                variant="secondary"
                size="sm"
                data-testid="drift-snooze-custom"
                disabled={resolved || busy !== ''}
                onClick={handleSnoozeSubmit}
              >
                Snooze
              </Button>
            </div>

            <div>
              <label
                htmlFor="drift-resolution-note"
                className="block text-xs font-medium text-slate-600 dark:text-slate-400 mb-1"
              >
                Resolution note (for the auditor)
              </label>
              <textarea
                id="drift-resolution-note"
                data-testid="drift-resolution-note"
                maxLength={2000}
                rows={2}
                value={resolutionNote}
                onChange={(mouseEvent) => setResolutionNote(mouseEvent.target.value)}
                placeholder="Why this is fine / how it was handled"
                className="w-full bg-white border border-slate-300 rounded-md py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
              />
            </div>
          </div>

          {/* Bridge into the guarded remediation loop (F7.3) */}
          <div className="pt-2 border-t border-slate-200 dark:border-slate-700" data-testid="drift-propose-area">
            <Button
              variant="primary"
              size="md"
              data-testid="drift-propose-fix"
              isLoading={busy === 'propose'}
              disabled={!event.project_id || !canEdit || proposalDrafted || resolved}
              title={
                !event.project_id
                  ? 'This event has no project binding, so a proposal cannot be targeted.'
                  : !canEdit
                    ? 'You need project edit access to commission a proposal.'
                    : undefined
              }
              onClick={() => void handlePropose()}
            >
              {proposalDrafted ? 'Drafted ✓' : 'Propose AI fix'}
            </Button>
            {!event.project_id && (
              <p className="mt-2 text-xs text-slate-500 dark:text-slate-400" data-testid="drift-propose-blocked">
                Event lacks a project binding — nothing to target a proposal at.
              </p>
            )}
          </div>
        </div>
      </motion.div>
  );

  if (variant === 'inline') {
    return (
      <div
        className="rounded-xl border border-slate-200 dark:border-slate-700 shadow-sm"
        data-testid="drift-detail-inline"
      >
        {inner}
      </div>
    );
  }

  return (
    <div
      className="fixed inset-0 bg-black/60 z-40 transition-opacity"
      data-testid="drift-detail-overlay"
      onClick={onClose}
    >
      {inner}
    </div>
  );
};

export default DriftInboxPage;
