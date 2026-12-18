// SPDX-License-Identifier: MPL-2.0
/**
 * CM Drift Inbox (kanban t_bfafae89) — project-scoped Layer B drift events.
 *
 * Read-only page: filters + pagination over `driftService.listEvents`, an
 * independent 30-day sparkline, and a scan-history ledger from
 * `driftService.listScans`. Every card degrades INDEPENDENTLY — a failing
 * scan history must not blank the event list, and vice versa.
 *
 * HONESTY RULES CARRIED OVER FROM THE SERVICE LAYER
 * --------------------------------------------------
 * - loading / error / genuinely-empty are THREE DIFFERENT pictures; a thrown
 *   Error is rendered, never swallowed into "no events".
 * - Badges render `effective_status` (server-corrected for elapsed snooze),
 *   NEVER the raw stored `status`.
 * - NULLs render as an em dash ("—"), never 0: an unattributed aggregate
 *   event says "unattributed", a running scan's duration says "—" (never a
 *   fabricated 0s), a null exit_code says "—".
 * - No chart library: the sparkline is div-based bars, bucketed by UTC day
 *   via `detected_at.slice(0, 10)` and labelled "day (UTC)".
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useParams } from 'react-router-dom';
import { RefreshCw } from 'lucide-react';

import Badge from '../ui/Badge';
import Button from '../ui/Button';
import Card from '../ui/Card';
import Select from '../ui/Select';
import { Skeleton } from '../ui/Skeleton';
import { driftService } from '../services/driftService';
import type {
  DriftComponentGroup,
  DriftEvent,
  DriftEventPage,
  DriftScanRecord,
} from '../services/driftService';

export const PAGE_SIZES = [25, 50] as const;
const DEFAULT_PAGE_SIZE = 25;
const SPARK_DAYS = 30;
const SCAN_WINDOW_LIMIT = 10;
const SEVERITY_CHIPS = ['critical', 'high', 'medium', 'low'] as const;

type LoadState = 'loading' | 'ready' | 'error';

/** Local copy of the page idiom — nulls and NaN both surface honestly. */
const localizeMoment = (iso: string | null | undefined): string => {
  if (!iso) return '\u2014';
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  return moment.toLocaleString();
};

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

const effectiveStatusBadgeVariant = (
  status: string,
): 'success' | 'warning' | 'info' | 'neutral' => {
  switch (status) {
    case 'open':
      return 'warning';
    case 'acknowledged':
      return 'info';
    case 'snoozed':
      return 'neutral';
    case 'resolved':
    case 'accepted':
      return 'success';
    default:
      return 'neutral';
  }
};

const sourceLabel = (source: string): string => {
  switch (source) {
    case 'ansible':
      return 'Ansible';
    case 'chef':
      return 'Chef';
    case 'puppet':
      return 'Puppet';
    case 'tofu':
    case 'tofu_sandbox':
      return 'OpenTofu';
    default:
      return source;
  }
};

/** Unknown-typed diff values are JSON.stringify'd; strings pass through raw. */
const formatDiffValue = (value: unknown): string =>
  typeof value === 'string' ? value : JSON.stringify(value);

const truncate = (value: string, max = 120): string =>
  value.length > max ? `${value.slice(0, max)}\u2026` : value;

const humanizeDuration = (ms: number): string => {
  const totalSeconds = Math.max(0, Math.round(ms / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) return `${hours}h ${minutes}m`;
  if (minutes > 0) return `${minutes}m ${seconds}s`;
  return `${seconds}s`;
};

const classificationLabel = (classification: string | null): React.ReactNode => {
  if (classification === 'in_sync') return 'In sync';
  if (classification === 'drift_detected') return 'Drift detected';
  if (classification === 'failed') return 'Failed';
  // NULL = the scan has not reported yet. A placeholder, not a verdict.
  return <span title="scan still running">{'\u2014'}</span>;
};

/** The last SPARK_DAYS UTC calendar days INCLUDING today, oldest first. */
const buildSparkDays = (): string[] => {
  const now = Date.now();
  const days: string[] = [];
  for (let i = SPARK_DAYS - 1; i >= 0; i -= 1) {
    days.push(new Date(now - i * 86400000).toISOString().slice(0, 10));
  }
  return days;
};

interface EventCardProps {
  event: DriftEvent;
}

const EventCard: React.FC<EventCardProps> = ({ event }) => {
  const [showDetail, setShowDetail] = useState(false);
  const advisory = event.advisory_only;

  return (
    <div
      data-testid="event-card"
      data-event-id={event.id}
      className={`rounded-lg p-4 ${
        advisory
          ? 'border-2 border-dashed border-amber-400 dark:border-amber-500'
          : 'border border-slate-300 dark:border-slate-600'
      }`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span data-testid="severity-badge">
          <Badge variant={severityBadgeVariant(event.severity)}>
            {String(event.severity).toUpperCase()}
          </Badge>
        </span>
        <Badge variant="neutral">{sourceLabel(event.source)}</Badge>
        {/* BADGE THE EFFECTIVE STATUS — the stored `status` may be stale by
            snooze arithmetic the server owns. */}
        <span data-testid="event-effective-status">
          <Badge variant={effectiveStatusBadgeVariant(event.effective_status)}>
            {event.effective_status}
          </Badge>
        </span>
        {advisory && (
          <span
            data-testid="advisory-tag"
            title="Chef why-run announcement — simulated, not proved drift"
          >
            <Badge variant="warning">ADVISORY</Badge>
          </span>
        )}
        {/* CARD P4.2 - backend-derived causality only; absent/null renders
            nothing, so legacy cards stay byte-identical. */}
        {event.causal_annotation && (
          <span
            data-testid="causal-annotation"
            title={event.causal_annotation.label}
          >
            <Badge variant="warning">INFRA-CAUSED</Badge>
          </span>
        )}
      </div>

      {event.causal_annotation && (
        <p
          data-testid="causal-annotation-detail"
          className="mt-1 text-xs text-amber-700 dark:text-amber-400"
        >
          {`${event.causal_annotation.label} — ${event.causal_annotation.infra_resource_address} detected ${localizeMoment(
            event.causal_annotation.infra_detected_at,
          )} (within ${event.causal_annotation.window_hours}h)`}
        </p>
      )}

      <div className="mt-2 flex flex-wrap items-center gap-3">
        {event.resource_address !== null ? (
          <code className="text-sm text-slate-800 dark:text-slate-200" data-testid="event-address">
            {event.resource_address}
          </code>
        ) : (
          <em className="text-sm italic text-slate-500 dark:text-slate-400">
            unattributed (aggregate event)
          </em>
        )}
        <span className="text-sm text-slate-600 dark:text-slate-400" data-testid="event-host">
          {event.resource_address !== null && event.resource_address.startsWith('host:')
            ? `Host: ${event.resource_address.slice('host:'.length)}`
            : <span title="host not encoded in this event's address">{'\u2014'}</span>}
        </span>
      </div>

      <div className="mt-1 flex flex-wrap gap-3 text-xs text-slate-500 dark:text-slate-400">
        <span data-testid="event-detected">{localizeMoment(event.detected_at)}</span>
        <span>workspace: {event.workspace_id}</span>
        {event.action !== null && <span>action: {event.action}</span>}
      </div>

      <div className="mt-2">
        <Button
          variant="ghost"
          size="sm"
          data-testid="event-detail-toggle"
          aria-expanded={showDetail}
          onClick={() => setShowDetail((current) => !current)}
        >
          {showDetail ? 'Hide detail' : 'Show detail'}
        </Button>
        {showDetail && (
          <div className="mt-2 space-y-1 rounded-md bg-slate-50 p-3 dark:bg-slate-900/40">
            {event.attribute_diff === null ? (
              <p className="text-xs text-slate-500 dark:text-slate-400">
                No parsed attribute diff — re-run a scan to attribute this event.
              </p>
            ) : event.attribute_diff.length === 0 ? (
              <p className="text-xs text-slate-500 dark:text-slate-400">
                No attribute-level detail recorded.
              </p>
            ) : (
              event.attribute_diff.map((diff, index) => {
                const before = formatDiffValue(diff.before);
                const after = formatDiffValue(diff.after);
                return (
                  <div
                    key={`${diff.attribute}-${index}`}
                    data-testid="event-diff-row"
                    className="text-xs text-slate-600 dark:text-slate-300"
                  >
                    <code>{diff.attribute}</code>{' '}
                    <span title={before}>{truncate(before)}</span>
                    {' \u2192 '}
                    <span title={after}>{truncate(after)}</span>
                  </div>
                );
              })
            )}
          </div>
        )}
      </div>
    </div>
  );
};

/**
 * Card P4.2 - one component's grouped slice: an Infrastructure lane and a
 * Configuration lane. The frontend renders ONLY what the backend grouped:
 * membership, order and counts all arrive precomputed in `page.groups`.
 */
const ComponentGroupCard: React.FC<{ group: DriftComponentGroup }> = ({ group }) => (
  <div
    data-testid="component-group"
    data-component-id={group.component_id}
    className="space-y-3 rounded-lg border border-slate-300 p-4 dark:border-slate-600"
  >
    <div
      data-testid="component-group-header"
      className="flex flex-wrap items-center gap-2"
    >
      <Badge variant="info">{group.component_id}</Badge>
      <span className="text-xs text-slate-500 dark:text-slate-400">
        project: {group.project_id ?? '—'}
      </span>
      <span
        data-testid="component-group-count"
        className="text-xs text-slate-500 dark:text-slate-400"
      >
        {group.event_count} event(s)
      </span>
    </div>

    <div>
      <h3 className="text-sm font-medium text-slate-700 dark:text-slate-300">
        Infrastructure
      </h3>
      <div data-testid="infra-lane" className="mt-1 space-y-2">
        {group.infra_events.length === 0 ? (
          <p
            data-testid="lane-empty"
            className="rounded-md border border-dashed border-slate-300 p-3 text-xs text-slate-500 dark:border-slate-600 dark:text-slate-400"
          >
            No infrastructure events on this page.
          </p>
        ) : (
          group.infra_events.map((event) => <EventCard key={event.id} event={event} />)
        )}
      </div>
    </div>

    <div>
      <h3 className="text-sm font-medium text-slate-700 dark:text-slate-300">
        Configuration
      </h3>
      <div data-testid="config-lane" className="mt-1 space-y-2">
        {group.config_events.length === 0 ? (
          <p
            data-testid="lane-empty"
            className="rounded-md border border-dashed border-slate-300 p-3 text-xs text-slate-500 dark:border-slate-600 dark:text-slate-400"
          >
            No configuration events.
          </p>
        ) : (
          group.config_events.map((event) => <EventCard key={event.id} event={event} />)
        )}
      </div>
    </div>
  </div>
);

interface ScanRowProps {
  scan: DriftScanRecord;
}

const ScanRow: React.FC<ScanRowProps> = ({ scan }) => {
  const [expanded, setExpanded] = useState(false);
  // finished_at NULL = still running: "\u2014", never a fabricated 0s duration.
  const duration =
    scan.finished_at !== null
      ? humanizeDuration(
          new Date(scan.finished_at).getTime() - new Date(scan.started_at).getTime(),
        )
      : '\u2014';

  return (
    <div className="border-b border-slate-200 py-2 last:border-b-0 dark:border-slate-700">
      <div className="flex flex-wrap items-center gap-3 text-sm text-slate-700 dark:text-slate-300">
        <span>{localizeMoment(scan.started_at)}</span>
        <Badge variant="neutral">{scan.tool}</Badge>
        <Badge
          variant={scan.status === 'completed' ? 'success' : scan.status === 'failed' ? 'danger' : 'neutral'}
        >
          {scan.status}
        </Badge>
        <span>{classificationLabel(scan.classification)}</span>
        <span className="text-xs text-slate-500 dark:text-slate-400">
          exit: {scan.exit_code === null ? '\u2014' : scan.exit_code}
        </span>
        <span className="text-xs text-slate-500 dark:text-slate-400">{duration}</span>
        <Button
          size="sm"
          variant="outline"
          data-testid={`view-report-${scan.id}`}
          onClick={() => setExpanded((current) => !current)}
        >
          View Report
        </Button>
      </div>
      {/* No server-side report endpoint exists for CM scans (drift_scans carries
          no log payload column) — this inline expansion IS the report view:
          the full stored record, nothing fabricated. */}
      {expanded && (
        <div
          data-testid={`scan-report-${scan.id}`}
          className="mt-2 space-y-1 rounded-md bg-slate-50 p-3 text-xs text-slate-600 dark:bg-slate-900/40 dark:text-slate-300"
        >
          <div>
            scan id: <code className="font-mono">{scan.id}</code>
          </div>
          <div>workspace: {scan.workspace_id}</div>
          <div>layer: {scan.layer}</div>
          <div>tool: {scan.tool}</div>
          <div>status: {scan.status}</div>
          <div>classification: {scan.classification === null ? '\u2014' : scan.classification}</div>
          <div>exit_code: {scan.exit_code === null ? '\u2014' : scan.exit_code}</div>
          <div>started_at: {scan.started_at} ({localizeMoment(scan.started_at)})</div>
          <div>
            finished_at:{' '}
            {scan.finished_at === null
              ? '\u2014 (still running)'
              : `${scan.finished_at} (${localizeMoment(scan.finished_at)})`}
          </div>
        </div>
      )}
    </div>
  );
};

interface DriftInboxProps {
  /** Optional override; falls back to the ':id' route param. */
  projectId?: string;
}

const DriftInbox: React.FC<DriftInboxProps> = ({ projectId: projectIdProp }) => {
  const params = useParams<{ id: string }>();
  const projectId = projectIdProp ?? params.id ?? null;

  // Filters
  const [tool, setTool] = useState('');
  const [severities, setSeverities] = useState<string[]>([]);
  const [since, setSince] = useState('');
  const [until, setUntil] = useState('');

  // Paginated event list
  const [offset, setOffset] = useState(0);
  const [pageSize, setPageSize] = useState<number>(DEFAULT_PAGE_SIZE);
  const [page, setPage] = useState<DriftEventPage>({ items: [], total: 0 });
  const [listState, setListState] = useState<LoadState>('loading');
  const [listError, setListError] = useState('');
  // Monotonic request token: a late response whose token went stale is DROPPED.
  const requestSeq = useRef(0);

  // Sparkline (own fetch, degrades independently)
  const [sparkItems, setSparkItems] = useState<DriftEvent[]>([]);
  const [sparkTotal, setSparkTotal] = useState(0);
  const [sparkState, setSparkState] = useState<LoadState>('loading');
  const [sparkError, setSparkError] = useState('');

  // Scan history (own fetch, degrades independently)
  const [scans, setScans] = useState<DriftScanRecord[]>([]);
  const [scansState, setScansState] = useState<LoadState>('loading');
  const [scansError, setScansError] = useState('');

  const loadEvents = useCallback(async () => {
    if (!projectId) return;
    const token = ++requestSeq.current;
    setListState('loading');
    setListError('');
    try {
      const result = await driftService.listEvents({
        project_id: projectId,
        source: tool || undefined,
        severity: severities.length > 0 ? severities : undefined,
        since: since ? `${since}T00:00:00Z` : undefined,
        until: until ? `${until}T23:59:59Z` : undefined,
        limit: pageSize,
        offset,
      });
      if (token !== requestSeq.current) return; // stale — a newer request won
      setPage(result);
      setListState('ready');
    } catch (err) {
      if (token !== requestSeq.current) return;
      setListError(err instanceof Error ? err.message : String(err));
      setListState('error');
    }
  }, [projectId, tool, severities, since, until, pageSize, offset]);

  const loadSparkline = useCallback(async () => {
    if (!projectId) return;
    setSparkState('loading');
    setSparkError('');
    try {
      const result = await driftService.listEvents({
        project_id: projectId,
        // The API's source filter is single-value equality; '' means "all tools"
        // and is omitted rather than invented as a multi-value filter.
        source: tool || undefined,
        since: new Date(Date.now() - SPARK_DAYS * 86400000).toISOString(),
        limit: 200,
      });
      setSparkItems(result.items);
      setSparkTotal(result.total);
      setSparkState('ready');
    } catch (err) {
      setSparkError(err instanceof Error ? err.message : String(err));
      setSparkState('error');
    }
  }, [projectId, tool]);

  const loadScans = useCallback(async () => {
    if (!projectId) return;
    setScansState('loading');
    setScansError('');
    try {
      // NOT tool-filtered: the scans API has no tool filter — badge each row
      // with its tool instead of pretending we filtered.
      const result = await driftService.listScans({ project_id: projectId, limit: SCAN_WINDOW_LIMIT });
      setScans(result.items);
      setScansState('ready');
    } catch (err) {
      setScansError(err instanceof Error ? err.message : String(err));
      setScansState('error');
    }
  }, [projectId]);

  useEffect(() => {
    void loadEvents();
  }, [loadEvents]);

  useEffect(() => {
    void loadSparkline();
  }, [loadSparkline]);

  useEffect(() => {
    void loadScans();
  }, [loadScans]);

  const handleRefresh = useCallback(() => {
    void loadEvents();
    void loadSparkline();
    void loadScans();
  }, [loadEvents, loadSparkline, loadScans]);

  const toggleSeverity = useCallback((severity: string) => {
    setSeverities((current) =>
      current.includes(severity) ? current.filter((s) => s !== severity) : [...current, severity],
    );
    setOffset(0);
  }, []);

  const filtersActive = tool !== '' || severities.length > 0 || since !== '' || until !== '';

  // Card P4.2: id -> event lookup for resolving `ungrouped_event_ids` without
  // re-ordering anything (items order is authoritative and untouched).
  const eventsById = useMemo(() => {
    const map = new Map<string, DriftEvent>();
    page.items.forEach((event) => map.set(event.id, event));
    return map;
  }, [page.items]);

  const sparkBars = useMemo(() => {
    const counts = new Map<string, number>();
    sparkItems.forEach((event) => {
      const day = (event.detected_at ?? '').slice(0, 10);
      if (!day) return;
      counts.set(day, (counts.get(day) ?? 0) + 1);
    });
    const bars = buildSparkDays().map((day) => ({ day, count: counts.get(day) ?? 0 }));
    const maxCount = Math.max(1, ...bars.map((bar) => bar.count));
    const windowTotal = bars.reduce((sum, bar) => sum + bar.count, 0);
    return { bars, maxCount, windowTotal };
  }, [sparkItems]);

  if (!projectId) {
    return (
      <div data-testid="drift-inbox-no-project" className="p-6 text-slate-700 dark:text-slate-300">
        No project selected — open the page from a project.
      </div>
    );
  }

  const shownFrom = offset + 1;
  const shownTo = Math.min(offset + pageSize, offset + page.total);

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-6 text-slate-700 dark:text-slate-300">
      {/* (a) Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold text-slate-900 dark:text-slate-100">CM Drift Inbox</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            Layer B configuration-management drift for project <code className="font-mono">{projectId}</code>
          </p>
        </div>
        <Button variant="outline" onClick={handleRefresh}>
          <RefreshCw className="mr-2 h-4 w-4" />
          Refresh
        </Button>
      </div>

      {/* (b) Sparkline — own fetch, independent tri-state */}
      <Card data-testid="drift-sparkline" header={
        <h2 className="text-lg font-medium text-slate-900 dark:text-slate-100">
          Drift trend — last 30 days
        </h2>
      }>
        {sparkState === 'loading' ? (
          <Skeleton className="h-24 w-full" />
        ) : sparkState === 'error' ? (
          <div className="flex items-center gap-3 text-sm text-red-600 dark:text-red-400">
            <span>Sparkline failed: {sparkError}</span>
            <Button size="sm" variant="ghost" onClick={() => void loadSparkline()}>
              Retry
            </Button>
          </div>
        ) : (
          <>
            <div className="flex items-end gap-[2px] h-24">
              {sparkBars.bars.map(({ day, count }) => (
                <div
                  key={day}
                  data-testid="spark-bar"
                  data-day={day}
                  data-count={count}
                  title={`${count} event(s) on ${day}`}
                  className={count > 0 ? 'flex-1 bg-orange-500' : 'flex-1 bg-slate-200 dark:bg-slate-700'}
                  style={
                    count > 0
                      ? { height: `${Math.max(2, Math.round((count / sparkBars.maxCount) * 100))}%` }
                      : { height: '2px' }
                  }
                />
              ))}
            </div>
            <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
              {sparkBars.windowTotal} event(s) in the last 30 days (day (UTC)).
              {sparkTotal > sparkItems.length &&
                ` showing newest ${sparkItems.length} of ${sparkTotal} \u2014 older days may be undercounted.`}
            </p>
          </>
        )}
      </Card>

      {/* (c) Filter bar */}
      <Card data-testid="drift-filters">
        <div className="flex flex-wrap items-end gap-4">
          <div className="w-44">
            {/* Tool '' deliberately OMITS the source param: the API's source
                filter is single-value equality (there is no multi-source
                filter to send). Provenance stays transparent via the per-card
                source badges instead of an invented filter. */}
            <Select
              label="Config tool"
              id="drift-tool-filter"
              data-testid="drift-tool-filter"
              value={tool}
              onChange={(e) => {
                setTool(e.target.value);
                setOffset(0);
              }}
            >
              <option value="">All tools</option>
              <option value="ansible">Ansible</option>
              <option value="chef">Chef</option>
              <option value="puppet">Puppet</option>
            </Select>
          </div>

          <div>
            <span className="mb-1.5 block text-sm font-medium text-slate-700 dark:text-slate-300">
              Severity
            </span>
            <div className="flex gap-2">
              {SEVERITY_CHIPS.map((severity) => {
                const selected = severities.includes(severity);
                return (
                  <button
                    key={severity}
                    type="button"
                    data-testid={`severity-chip-${severity}`}
                    aria-pressed={selected}
                    onClick={() => toggleSeverity(severity)}
                    className={`rounded-full px-3 py-1 text-xs font-medium capitalize transition-colors ${
                      selected
                        ? 'bg-slate-800 text-white dark:bg-slate-100 dark:text-slate-900'
                        : 'border border-slate-300 text-slate-600 hover:bg-slate-100 dark:border-slate-600 dark:text-slate-300 dark:hover:bg-slate-700'
                    }`}
                  >
                    {severity}
                  </button>
                );
              })}
            </div>
          </div>

          <div>
            <label
              htmlFor="drift-since"
              className="mb-1.5 block text-sm font-medium text-slate-700 dark:text-slate-300"
            >
              Detected since
            </label>
            <input
              id="drift-since"
              type="date"
              data-testid="drift-since"
              value={since}
              onChange={(e) => {
                setSince(e.target.value);
                setOffset(0);
              }}
              className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-50"
            />
          </div>

          <div>
            <label
              htmlFor="drift-until"
              className="mb-1.5 block text-sm font-medium text-slate-700 dark:text-slate-300"
            >
              Detected until
            </label>
            <input
              id="drift-until"
              type="date"
              data-testid="drift-until"
              value={until}
              onChange={(e) => {
                setUntil(e.target.value);
                setOffset(0);
              }}
              className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-50"
            />
          </div>

          {(since !== '' || until !== '') && (
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                setSince('');
                setUntil('');
                setOffset(0);
              }}
            >
              Clear dates
            </Button>
          )}
        </div>
      </Card>

      {/* (d) Event list */}
      <div data-testid="drift-event-list" className="space-y-3">
        {listState === 'loading' ? (
          <>
            <Skeleton className="h-28 w-full" />
            <Skeleton className="h-28 w-full" />
            <Skeleton className="h-28 w-full" />
          </>
        ) : listState === 'error' ? (
          <div className="rounded-lg border border-red-300 bg-red-50 p-4 dark:border-red-800 dark:bg-red-900/20">
            <p className="text-sm text-red-700 dark:text-red-300">
              Could not load drift events: {listError}
            </p>
            <Button size="sm" variant="outline" className="mt-2" onClick={() => void loadEvents()}>
              Try again
            </Button>
          </div>
        ) : page.items.length === 0 ? (
          <p className="rounded-lg border border-dashed border-slate-300 p-6 text-center text-sm text-slate-500 dark:border-slate-600 dark:text-slate-400">
            {filtersActive
              ? 'No events match the current filters.'
              : 'No CM drift recorded for this project yet.'}
          </p>
        ) : page.groups && page.groups.length > 0 ? (
          <>
            {/* CARD P4.2: the backend did the grouping - render its lanes,
                THEN the ungrouped events resolved from `items` (items order
                preserved via the id map). */}
            {page.groups.map((group) => (
              <ComponentGroupCard
                key={`${group.project_id ?? ''}-${group.component_id}`}
                group={group}
              />
            ))}
            {(page.ungrouped_event_ids ?? []).map((id) => {
              const event = eventsById.get(id);
              return event ? <EventCard key={id} event={event} /> : null;
            })}
          </>
        ) : (
          // LEGACY ZERO-DIFF: no groups envelope -> the flat path below is
          // exactly the historical render, untouched.
          page.items.map((event) => <EventCard key={event.id} event={event} />)
        )}
      </div>

      {/* (e) Pagination footer */}
      {listState === 'ready' && (
        <div
          data-testid="drift-pagination"
          className="flex flex-wrap items-center justify-between gap-3 text-sm"
        >
          <span className="text-slate-500 dark:text-slate-400">
            {page.total === 0
              ? 'No events'
              : `Showing ${shownFrom}\u2013${shownTo} of ${page.total}`}
          </span>
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              variant="secondary"
              data-testid="pagination-prev"
              disabled={offset === 0}
              onClick={() => setOffset((current) => Math.max(0, current - pageSize))}
            >
              Prev
            </Button>
            <Button
              size="sm"
              variant="secondary"
              data-testid="pagination-next"
              disabled={offset + pageSize >= page.total}
              onClick={() => setOffset((current) => current + pageSize)}
            >
              Next
            </Button>
            <div className="w-28">
              <Select
                label="Page size"
                value={String(pageSize)}
                onChange={(e) => {
                  setPageSize(Number(e.target.value));
                  setOffset(0);
                }}
              >
                {PAGE_SIZES.map((size) => (
                  <option key={size} value={size}>
                    {size} / page
                  </option>
                ))}
              </Select>
            </div>
          </div>
        </div>
      )}

      {/* (f) Scan history — independent tri-state; failure here never blanks
          the event list above. */}
      <Card data-testid="scan-history" header={
        <h2 className="text-lg font-medium text-slate-900 dark:text-slate-100">Recent CM scans</h2>
      }>
        {scansState === 'loading' ? (
          <Skeleton className="h-16 w-full" />
        ) : scansState === 'error' ? (
          <div className="flex items-center gap-3 text-sm text-red-600 dark:text-red-400">
            <span>Scan history failed: {scansError}</span>
            <Button size="sm" variant="ghost" onClick={() => void loadScans()}>
              Retry
            </Button>
          </div>
        ) : scans.length === 0 ? (
          <p className="text-sm text-slate-500 dark:text-slate-400">
            No CM scans recorded for this project yet.
          </p>
        ) : (
          scans.map((scan) => <ScanRow key={scan.id} scan={scan} />)
        )}
      </Card>
    </div>
  );
};

export default DriftInbox;
