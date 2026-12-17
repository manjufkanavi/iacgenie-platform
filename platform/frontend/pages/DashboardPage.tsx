// SPDX-License-Identifier: MPL-2.0
import React, { useState, useEffect, useCallback } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Badge from '../ui/Badge';
import PageHeader from '../layout/PageHeader';
import { ICONS } from '../constants.ts';
import { CloudProvider, Deployment, Generation, GenerationJob, JobStatus, OutputType, DeploymentStatus, Plan } from '../types';
import useCurrentProject from '../hooks/useCurrentProject';
import useCountUp from '../hooks/useCountUp';
import { generationService } from '../services/generationService';
import { deploymentService, DeploymentRecord } from '../services/deploymentService';
import { billingService, BillingInfo } from '../services/billingService';
import { projectService } from '../services/projectService';
import FirstRunWizard from '../components/FirstRunWizard';
import {
  markFirstRunCompleted,
  shouldAutoOpenFirstRun,
  shouldShowBillingUpsell,
} from '../components/firstRunState';
import toast from 'react-hot-toast';
import { bucketFromRunStatus, formatRunDateStamp, humanizeRunStatus, parseRunTimestamp, runDetailPath, truncateAtWordBoundary } from '../utils/runLabels';
import { workflowService } from '../services/workflowService';
import { driftService } from '../services/driftService';
import { EmptyState } from '../ui/EmptyState';
import Reveal from '../components/Reveal';
import Sparkline from '../ui/Sparkline';
import { stagger } from '../lib/motion';
// P3.1 — lucide components (SVGProps-compatible) for EmptyState + attention strip chips.
import { Box, Radar, AlertTriangle, Sparkles, Check, ClipboardCheck } from 'lucide-react';

// Error boundary for dashboard section
class DashboardErrorBoundary extends React.Component<any, { hasError: boolean, error: any }> {
  constructor(props: any) {
    super(props);
    this.state = { hasError: false, error: null };
  }
  static getDerivedStateFromError(error: any) {
    return { hasError: true, error };
  }
  componentDidCatch(_error: any, _errorInfo: any) {
    // Log error if needed
    // console.error('Dashboard error boundary:', error, errorInfo);
  }
  render() {
    if (this.state.hasError) {
      return (
        <div className="space-y-6">
          <div>
            <h1 className="text-3xl font-bold text-slate-900 dark:text-slate-50">Dashboard</h1>
            <p className="mt-1 text-slate-600 dark:text-slate-400">A dashboard error occurred.</p>
          </div>
          <Card className="p-6 border-red-200 bg-red-50">
            <div className="flex items-center space-x-3">
              <div className="flex-shrink-0">
                <div className="w-10 h-10 bg-red-500 rounded-lg flex items-center justify-center text-white"><AlertTriangle className="h-5 w-5" aria-hidden="true" /></div>
              </div>
              <div className="flex-1">
                <h4 className="font-semibold text-red-800">Dashboard Error</h4>
                <p className="text-sm text-red-700">{this.state.error?.message || 'Unknown error'}</p>
              </div>
              <Button variant="secondary" size="sm" onClick={() => window.location.reload()}>Reload</Button>
            </div>
          </Card>
        </div>
      );
    }
    return this.props.children;
  }
}

/**
 * Stat tile. U1.7: every tile is a real doorway — pass `href` and the whole card
 * becomes a <Link> to the page that already knows how to show that number.
 * Tiles without a destination stay inert rather than pretending to filter.
 */
const SummaryCard: React.FC<{
  icon: React.ReactNode,
  title: string,
  value: string | number,
  href?: string,
  sub?: React.ReactNode,
  /** Small +/- delta vs the previous period; omitted when data is unavailable. */
  delta?: { text: string, positive: boolean } | null,
  /** Last 7-14 days trend rendered as an inline sparkline under the number. */
  spark?: number[],
}> = ({ icon, title, value, href, sub, delta, spark }) => {
    // UX-R7 — numeric KPIs count up on mount (instant under reduced motion or
    // bare jsdom); a string value, if ever passed, renders as-is. The link's
    // aria-label keeps the RAW value: assistive tech hears the verified total
    // at once while the visible digits glide.
    const animatedValue = useCountUp(typeof value === 'number' ? value : 0);
    const displayValue = typeof value === 'number' ? animatedValue : value;
    const tile = (
        <Card data-testid="dashboard-stats-card" className="flex items-center p-4 sm:p-5 transition hover:shadow-md">
            <div className="p-2.5 sm:p-3 rounded-xl bg-slate-100 text-slate-500 dark:bg-slate-700/60 dark:text-slate-400 flex-shrink-0">
                {icon}
            </div>
            <div className="ml-4 min-w-0 flex-1">
                <p className="text-xs font-bold text-slate-600 dark:text-slate-400 uppercase tracking-wider truncate">{title}</p>
                <div className="flex items-center gap-2 min-w-0">
                    <p className="text-lg sm:text-xl font-bold text-slate-900 dark:text-slate-50 mt-0.5 truncate tabular-nums">{displayValue}</p>
                    {delta != null && (
                        <span
                            data-testid={`dashboard-kpi-delta-${title.toLowerCase().replace(/\s+/g, '-')}`}
                            className={`text-[11px] font-bold px-1.5 py-0.5 rounded-full whitespace-nowrap ${delta.positive ? 'text-emerald-600 bg-emerald-500/10 dark:text-emerald-400' : 'text-rose-600 bg-rose-500/10 dark:text-rose-400'}`}
                        >
                            {delta.text}
                        </span>
                    )}
                </div>
                {spark != null && spark.length > 0 && (
                    <Sparkline data={spark} className="mt-1" />
                )}
                {sub != null && (<p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400 truncate">{sub}</p>)}
            </div>
        </Card>
    );

    if (!href) return tile;

    return (
        <Link
            to={href}
            data-testid="dashboard-stat-link"
            aria-label={`${title}: ${value} — open details`}
            className="block rounded-xl focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary"
        >
            {tile}
        </Link>
    );
};

const UsageBar: React.FC<{ label: string, current: number, max: number }> = ({ label, current, max }) => (
    <div data-testid={`usage-bar-${label.toLowerCase()}`}>
        <div className="flex justify-between text-xs font-bold text-slate-600 dark:text-slate-400 uppercase tracking-wider mb-1.5">
            <span>{label}</span>
            <span className="text-slate-700 dark:text-slate-200">{current} / {max}</span>
        </div>
        <div className="w-full bg-slate-100 dark:bg-slate-700 rounded-full h-2">
            <div className="bg-orange-500 h-2 rounded-full transition-all duration-500" style={{ width: `${max > 0 ? (current / max) * 100 : 0}%` }}></div>
        </div>
    </div>
);

/** Provider-colored status dot for deployment rows (AWS/GCP/Azure/LocalStack). */
/**
 * Simplified full-width activity chart: paired daily bars (generations vs
 * deployments) for the last N days, fed by the same 14-day counts that drive
 * the KPI sparklines. Compressed h-48 band per the dashboard redesign brief.
 */
const ActivityTrendChart: React.FC<{ generations: number[], deployments: number[] }> = ({ generations, deployments }) => {
    const days = Math.max(generations.length, deployments.length, 1);
    const pad = (series: number[]): number[] => {
        const out = new Array<number>(days).fill(0);
        series.forEach((v, i) => { out[i] = v; });
        return out;
    };
    const genSeries = pad(generations);
    const depSeries = pad(deployments);
    const maxVal = Math.max(...genSeries, ...depSeries, 1);
    const DAY_MS = 24 * 60 * 60 * 1000;
    const startOfToday = new Date(); startOfToday.setHours(0, 0, 0, 0);
    const labels = Array.from({ length: days }, (_, i) =>
        formatRunDateStamp(new Date(startOfToday.getTime() - (days - 1 - i) * DAY_MS)) || ''
    );
    return (
        <div data-testid="activity-trend-chart" className="w-full">
            <div className="flex items-end gap-1 h-48" role="img" aria-label="Generations and deployments per day over the last 14 days">
                {Array.from({ length: days }).map((_, i) => (
                    <div
                        key={i}
                        className="flex-1 flex items-end justify-center gap-0.5 h-full"
                        title={`${labels[i]}: ${genSeries[i]} run${genSeries[i] === 1 ? '' : 's'}, ${depSeries[i]} deployment${depSeries[i] === 1 ? '' : 's'}`}
                    >
                        <div
                            data-testid={`activity-bar-generations-${i}`}
                            className="w-1/3 min-h-[2px] rounded-t bg-brand-primary transition-all duration-500"
                            style={{ height: `${Math.max((genSeries[i] / maxVal) * 100, genSeries[i] > 0 ? 3 : 0.75)}%`, opacity: genSeries[i] > 0 ? 1 : 0.25 }}
                        />
                        <div
                            data-testid={`activity-bar-deployments-${i}`}
                            className="w-1/3 min-h-[2px] rounded-t bg-blue-500 transition-all duration-500"
                            style={{ height: `${Math.max((depSeries[i] / maxVal) * 100, depSeries[i] > 0 ? 3 : 0.75)}%`, opacity: depSeries[i] > 0 ? 1 : 0.25 }}
                        />
                    </div>
                ))}
            </div>
            <div className="mt-2 flex gap-1" aria-hidden="true">
                {labels.map((label, i) => (
                    <span key={i} className="flex-1 text-center text-[10px] leading-tight text-slate-400 dark:text-slate-500 truncate">
                        {i % 2 === 0 ? label : ''}
                    </span>
                ))}
            </div>
            <div className="mt-3 flex items-center gap-4 text-xs text-slate-500 dark:text-slate-400">
                <span className="inline-flex items-center gap-1.5"><span className="w-2 h-2 rounded-sm bg-brand-primary" aria-hidden="true" />Generations</span>
                <span className="inline-flex items-center gap-1.5"><span className="w-2 h-2 rounded-sm bg-blue-500" aria-hidden="true" />Deployments</span>
            </div>
        </div>
    );
};

export const getProviderDotClass = (provider?: string | null): string => {
    switch (String(provider ?? '').toLowerCase()) {
        case 'aws':
            return 'bg-amber-500';
        case 'gcp':
            return 'bg-blue-500';
        case 'azure':
            return 'bg-sky-500';
        case 'localstack':
            return 'bg-teal-500';
        default:
            return 'bg-slate-400';
    }
};

export const getStatusVariant = (status: JobStatus | DeploymentStatus): 'success' | 'danger' | 'warning' | 'info' => {
    // Generations speak UPPER_SNAKE ('COMPLETED'), deployments Title Case
    // ('In Progress') — normalise once instead of duplicating the switch.
    switch (String(status ?? '').toLowerCase()) {
        case 'completed':
        case 'success':
            return 'success';
        case 'failed':
            return 'danger';
        case 'in progress':
        case 'running':
        case 'in_progress':
            return 'warning';
        default:
            return 'info';
    }
}

const DashboardPage: React.FC = () => {
  const navigate = useNavigate();
  // Zustand state hooks (always at top)
  const { projectId, project } = useCurrentProject();
  const noProject = !projectId;

  // Local UI state
  const [recentGenerations, setRecentGenerations] = useState<Generation[]>([]);
  const [recentDeployments, setRecentDeployments] = useState<DeploymentRecord[]>([]);
  const [billingInfo, setBillingInfo] = useState<BillingInfo | null>(null);
  const [isLoadingGenerations, setIsLoadingGenerations] = useState(true);
  const [isLoadingDeployments, setIsLoadingDeployments] = useState(true);
  const [isLoadingBilling, setIsLoadingBilling] = useState(true);
  const [errorGenerations, setErrorGenerations] = useState<string | null>(null);
  const [errorDeployments, setErrorDeployments] = useState<string | null>(null);
  // P0.4: honest totals, independent of the 5-row display slices below.
  const [generationTotal, setGenerationTotal] = useState(0);
  const [deploymentTotal, setDeploymentTotal] = useState(0);
  // UX2 — trend context rendered under the KPI tiles (Runs weekly delta, last deployment).
  const [runsThisWeek, setRunsThisWeek] = useState(0);
  // Dashboard redesign — deltas vs the previous period + 14-day trends for the
  // KPI sparklines and the full-width Activity Trend chart. Computed from the
  // FULL generation/deployment lists (never the 5-row display slice).
  const [runsPrevWeek, setRunsPrevWeek] = useState(0);
  const [runsTrend, setRunsTrend] = useState<number[]>([]);
  const [deploymentsTrend, setDeploymentsTrend] = useState<number[]>([]);
  const [avgGenerationSeconds, setAvgGenerationSeconds] = useState<number | null>(null);
  const [lastDeploymentAt, setLastDeploymentAt] = useState<string | null>(null);
  // P3.1 — attention counts for the "Needs attention" strip (zero = chip omitted).
  const [awaitingReviewCount, setAwaitingReviewCount] = useState(0);
  const [openDriftCount, setOpenDriftCount] = useState(0);
  const [awaitingApprovalCount, setAwaitingApprovalCount] = useState(0);
  const [failedDeploymentCount, setFailedDeploymentCount] = useState(0);
  // UX11 — freshness: when did the last fetch settle, and how many runs are still moving?
  const [lastLoadedAt, setLastLoadedAt] = useState<number | null>(null);
  const [runsInProgress, setRunsInProgress] = useState(0);
  const [, setFreshTick] = useState(0);

  // U1.1 onboarding signals.
  // `knownProjects === null` means "we have not heard back yet" — every CTA
  // decision below treats UNKNOWN as "do not claim anything".
  const [projectIds, setProjectIds] = useState<string[] | null>(null);
  const [isWizardOpen, setIsWizardOpen] = useState(false);
  const wizardAutoOpened = React.useRef(false);

  // UX11 — freshness means "we looked": every fetch SETTLEMENT (success OR
  // failure) marks the timestamp; error banners remain the signal for failure.
  const markLoaded = useCallback(() => setLastLoadedAt(Date.now()), []);

  // UX11 — relative-time refresher: without a tick, "2 min ago" goes stale.
  useEffect(() => {
    const id = setInterval(() => setFreshTick(t => t + 1), 60_000);
    return () => clearInterval(id);
  }, []);

  // UX11 — component-local formatter for the header freshness line.
  const formatUpdatedAgo = (): string => {
    if (lastLoadedAt === null) return '';
    const mins = Math.floor((Date.now() - lastLoadedAt) / 60_000);
    if (mins < 1) return 'just now';
    if (mins < 60) return `${mins} min ago`;
    return formatRunDateStamp(new Date(lastLoadedAt));
  };

  // Data loading hooks (granular, robust)
  const loadGenerations = useCallback(async () => {
    if (noProject || !projectId) return;
    setIsLoadingGenerations(true);
    setErrorGenerations(null);
    try {
      const res = await generationService.listGenerations(projectId);
      const all = Array.isArray(res?.generations) ? res!.generations : [];
      // UX2 — how many generations landed in the last 7 days (trend context for the Runs tile).
      const weekAgo = Date.now() - 7 * 24 * 60 * 60 * 1000;
      setRunsThisWeek(all.filter(g => { const ts = parseRunTimestamp((g as any).createdAt ?? (g as any).created_at); return ts !== null && ts.getTime() >= weekAgo; }).length);
      // Delta context — same predicate shifted one week back (7-14 days ago).
      const twoWeeksAgo = weekAgo - 7 * 24 * 60 * 60 * 1000;
      setRunsPrevWeek(all.filter(g => { const ts = parseRunTimestamp((g as any).createdAt ?? (g as any).created_at); return ts !== null && ts.getTime() >= twoWeeksAgo && ts.getTime() < weekAgo; }).length);
      // 14-day daily run counts (oldest -> today) for the sparkline + chart band.
      const DAY_MS = 24 * 60 * 60 * 1000;
      const startOfToday = new Date(); startOfToday.setHours(0, 0, 0, 0);
      const windowStart = startOfToday.getTime() - 13 * DAY_MS;
      const genDaily = new Array<number>(14).fill(0);
      for (const g of all) {
        const ts = parseRunTimestamp((g as any).createdAt ?? (g as any).created_at);
        if (!ts) continue;
        const idx = Math.floor((ts.getTime() - windowStart) / DAY_MS);
        if (idx >= 0 && idx < 14) genDaily[idx] += 1;
      }
      setRunsTrend(genDaily);
      // Average generation time: mean(completedAt - createdAt) over completed runs.
      const durations = all
        .map(g => {
          const started = parseRunTimestamp((g as any).createdAt ?? (g as any).created_at);
          const finished = parseRunTimestamp((g as any).completedAt);
          if (!started || !finished) return null;
          const secs = (finished.getTime() - started.getTime()) / 1000;
          return secs >= 0 ? secs : null;
        })
        .filter((secs): secs is number => secs !== null);
      setAvgGenerationSeconds(durations.length > 0 ? durations.reduce((a, b) => a + b, 0) / durations.length : null);
      // UX11 — in-progress count from the FULL list. bucketFromRunStatus is the
      // Runs board predicate; the generation domain's own 'IN_PROGRESS' status
      // degrades to 'unknown' there, so count it as running too.
      setRunsInProgress(all.filter(g => {
        const status = String((g as any).status ?? '').trim().toUpperCase();
        return bucketFromRunStatus(status) === 'running' || status === 'IN_PROGRESS';
      }).length);
      // Mounted GET /api/generations/{id} (crud.py) returns the COMPLETE list
      // (no server pagination), so the pre-slice length IS the true total.
      // If the backend ever paginates, its totalItems wins.
      setGenerationTotal(res?.pagination?.totalItems ?? all.length);
      setRecentGenerations(all.slice(0, 5).map(g => ({ ...g, provider: g.provider as CloudProvider })) as Generation[]);
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Failed to load generations';
      setErrorGenerations(msg);
      toast.error(msg);
    } finally {
      setIsLoadingGenerations(false);
      markLoaded();
    }
  }, [projectId, noProject, markLoaded]);

  useEffect(() => {
    void loadGenerations();
  }, [loadGenerations]);

  // U1.7 — a failed generation can be retried from the dashboard: the endpoint
  // exists (`generationService.retryGeneration` -> POST /api/generations/:pid/:gid/retry).
  const [retryingGenerationId, setRetryingGenerationId] = useState<string | null>(null);

  const handleRetryGeneration = async (generation: Generation) => {
    if (!projectId) return;
    setRetryingGenerationId(generation.id);
    try {
      await generationService.retryGeneration(projectId, generation.id);
      toast.success('Retry started — refreshing the list.');
      await loadGenerations();
    } catch (err: any) {
      toast.error(err?.message || 'Could not retry this generation.');
    } finally {
      setRetryingGenerationId(null);
    }
  };

  useEffect(() => {
    if (noProject) return;
    setIsLoadingDeployments(true);
    setErrorDeployments(null);
    deploymentService.listDeployments(projectId)
      .then(deployments => {
        // crud.py sends no `total` field; this count is "all deployments
        // returned by the list endpoint" — the backend returns the complete
        // list, so the pre-slice length is the honest total.
        const all = Array.isArray(deployments) ? deployments : [];
        setDeploymentTotal(all.length);
        // P3.1: counted BEFORE the 5-row slice — the strip must never lie.
        setFailedDeploymentCount(all.filter(d => String(d.status).toLowerCase() === 'failed').length);
        // UX2 — latest deployment timestamp over the FULL list (max ISO string or null).
        const latest = all.reduce<string | null>((acc, d) => {
          const ts = parseRunTimestamp((d as any).createdAt ?? (d as any).created_at);
          if (!ts) return acc;
          const iso = ts.toISOString();
          return acc === null || iso > acc ? iso : acc;
        }, null);
        setLastDeploymentAt(latest);
        // 14-day daily deployment counts for the sparkline + chart band.
        const DEP_DAY_MS = 24 * 60 * 60 * 1000;
        const depStartOfToday = new Date(); depStartOfToday.setHours(0, 0, 0, 0);
        const depWindowStart = depStartOfToday.getTime() - 13 * DEP_DAY_MS;
        const depDaily = new Array<number>(14).fill(0);
        for (const d of all) {
          const ts = parseRunTimestamp((d as any).createdAt ?? (d as any).created_at);
          if (!ts) continue;
          const idx = Math.floor((ts.getTime() - depWindowStart) / DEP_DAY_MS);
          if (idx >= 0 && idx < 14) depDaily[idx] += 1;
        }
        setDeploymentsTrend(depDaily);
        setRecentDeployments(all.slice(0, 5));
      })
      .catch(err => {
        const msg = err instanceof Error ? err.message : 'Failed to load deployments';
        setErrorDeployments(msg);
        toast.error(msg);
      })
      .finally(() => { setIsLoadingDeployments(false); markLoaded(); });
  }, [projectId, noProject]);

  // P3.1 — attention counts for the "Needs attention" strip.
  useEffect(() => {
    if (noProject || !projectId) return;
    let cancelled = false;
    // Backend /api/workflow validates `status` against SessionState and 400s on
    // anything else, so review counts fetch a page and bucket client-side — the
    // same predicate the Runs board's "Needs you" chip uses, so the strip count
    // always equals what the deep link lands on. A failed fetch yields 0 and the
    // chip is omitted: we never print a number we could not verify.
    workflowService.getPipelines({ limit: 100 })
      .then(res => {
        markLoaded();
        if (cancelled) return;
        const sessions = Array.isArray(res?.data?.sessions) ? res.data.sessions : [];
        setAwaitingReviewCount(
          sessions.filter(s => bucketFromRunStatus((s as any)?.status) === 'awaiting_human').length
        );
      })
      .catch(() => { markLoaded(); if (!cancelled) setAwaitingReviewCount(0); });
    driftService.listEvents({ project_id: projectId, status: ['open'], limit: 1 })
      .then(page => { markLoaded(); if (!cancelled) setOpenDriftCount(Number(page?.total ?? 0)); })
      .catch(() => { markLoaded(); if (!cancelled) setOpenDriftCount(0); });
    // T8 — kanban t_120ff457: SERVER-computed fleet counts (never derived from a loaded
    // page); the awaiting-approval chip reads awaiting_approval_count (drafted|gated
    // proposals, same project scope). A failed fetch yields 0 and the chip is omitted.
    driftService.getSummary({ project_id: projectId })
      .then(summary => { markLoaded(); if (!cancelled) setAwaitingApprovalCount(Number(summary?.awaiting_approval_count ?? 0)); })
      .catch(() => { markLoaded(); if (!cancelled) setAwaitingApprovalCount(0); });
    return () => { cancelled = true; };
  }, [projectId, noProject]);

  // U1.7 — billing is OPTIONAL for a young project: the endpoint 404s until a
  // subscription exists. That is an absent setup, not a malfunction, so the
  // failure is swallowed deliberately (no toast, no red chip) and the widget
  // below degrades to a calm "not set up yet" state.
  useEffect(() => {
    if (noProject) return;
    let cancelled = false;
    setIsLoadingBilling(true);
    billingService.getBillingInfo(projectId)
      .then(billing => { if (!cancelled) setBillingInfo(billing ?? null); })
      .catch(() => { if (!cancelled) setBillingInfo(null); })
      .finally(() => { markLoaded(); if (!cancelled) setIsLoadingBilling(false); });
    return () => { cancelled = true; };
  }, [projectId, noProject]);

  // How many projects exist at all? Drives the first-run hero + auto-tour.
  useEffect(() => {
    let cancelled = false;
    projectService
      .listProjects()
      .then((rows) => {
        if (cancelled) return;
        setProjectIds(Array.isArray(rows) ? rows.map((row: any) => row?.id).filter(Boolean) : []);
      })
      .catch(() => {
        if (!cancelled) setProjectIds(null);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (wizardAutoOpened.current) return;
    if (projectIds === null) return;
    // NB: the predicate takes "does this account HAVE projects", not isEmpty.
    if (!shouldAutoOpenFirstRun(projectIds.length > 0)) return;
    wizardAutoOpened.current = true;
    setIsWizardOpen(true);
  }, [projectIds]);

  const hasNoProjects = projectIds !== null && projectIds.length === 0;
  const showBillingUpsell = shouldShowBillingUpsell(recentGenerations);

  const lastRunCandidate = recentGenerations && recentGenerations.length > 0
    ? new Date((recentGenerations[0] as any).createdAt || (recentGenerations[0] as any).created_at)
    : null;
  // Dashboard stats (safe defaults)
  const dashboardStats = {
    totalGenerations: generationTotal,
    totalDeployments: deploymentTotal,
    lastRun: lastRunCandidate && !isNaN(lastRunCandidate.getTime())
      ? (formatRunDateStamp(lastRunCandidate) || lastRunCandidate.toISOString().slice(0, 10))
      : 'Never',
  };

  // Get current plan safely
  const currentPlan = (billingInfo?.plan as Plan) || 'Free';

  // Defensive helpers for usage
  const generationsUsage = {
    current: billingInfo?.usage?.generations?.current ?? 0,
    limit: billingInfo?.usage?.generations?.limit ?? 0
  };
  const deploymentsUsage = {
    current: billingInfo?.usage?.deployments?.current ?? 0,
    limit: billingInfo?.usage?.deployments?.limit ?? 0
  };

  // Data conversion helpers
  const convertGenerationToDisplay = (gen: Generation): GenerationJob => {
    const ts = new Date((gen as any).createdAt || (gen as any).created_at);
    return {
      id: gen.id,
      // Slash-free, locale-independent stamp (same helper the Runs board uses).
      timestamp: isNaN(ts.getTime()) ? '' : formatRunDateStamp(ts),
      status: gen.status as JobStatus,
      provider: gen.provider as CloudProvider,
      output: OutputType.OPENTOFU,
      prompt: gen.prompt
    };
  };
  const convertDeploymentToDisplay = (dep: DeploymentRecord): Deployment => ({
    id: dep.id,
    projectName: dep.id,
    type: OutputType.OPENTOFU,
    provider: dep.provider as CloudProvider,
    status: dep.status as DeploymentStatus,
    createdAt: dep.createdAt,
    timestamp: formatRunDateStamp(dep.createdAt) || dep.createdAt
  });

  // Fallback for missing project
  if (noProject) {
    return (
      <div className="space-y-6" data-testid="dashboard-page">
        <PageHeader 
          title="Dashboard" 
          subtitle={hasNoProjects ? 'Nothing here yet — let’s set up your first project.' : 'No project selected.'} 
        />

        {/* U1.1 primary CTA — only claimed when we KNOW there are zero projects */}
        {hasNoProjects && (
          <Card data-testid="dashboard-onboarding-hero" className="p-6 sm:p-8 border-brand-primary/20 bg-brand-primary/5">
            <h2 className="text-xl font-bold text-slate-900 dark:text-slate-50">Create your first project</h2>
            <p className="mt-2 text-sm text-slate-600 dark:text-slate-400 max-w-2xl">
              A project holds your runs, generations and environments. The guided tour takes you from an empty account
              to a first generated artefact in four short steps.
            </p>
            <div className="mt-5 flex flex-wrap items-center gap-3">
              <Button variant="primary" size="md" data-testid="dashboard-create-project-cta" onClick={() => setIsWizardOpen(true)}>
                Create your first project
              </Button>
              <Button variant="secondary" size="md" onClick={() => navigate('/settings')}>
                Open project settings
              </Button>
            </div>
          </Card>
        )}

        <Card data-testid="no-project-alert" className="p-6 border-orange-200 bg-orange-50">
          <div className="flex items-center space-x-3">
            <div className="flex-shrink-0">
              <div className="w-10 h-10 bg-orange-500 rounded-lg flex items-center justify-center text-white"><AlertTriangle className="h-5 w-5" aria-hidden="true" /></div>
            </div>
            <div className="flex-1">
              <h4 className="font-semibold text-orange-850">No Project Selected</h4>
              <p className="text-sm text-orange-700">Please create a new project or select an existing one to view your dashboard.</p>
            </div>
            <Button variant="primary" size="sm" onClick={() => navigate('/settings')}>Go to Project Settings</Button>
          </div>
        </Card>

        <FirstRunWizard isOpen={isWizardOpen} onClose={() => { markFirstRunCompleted(); setIsWizardOpen(false); }} />
      </div>
    );
  }

  // Main dashboard UI with error boundaries and skeletons
  return (
    <DashboardErrorBoundary>
      <div className="space-y-6" data-testid="dashboard-page">
        {/* Page Header */}
        <Reveal delay={stagger(0)}>
        <div data-testid="welcome-message">
          <PageHeader
            title="Dashboard"
            subtitle={`Welcome back! Here's an overview of your ${project?.name || 'project'}.`}
            actions={
              <Button variant="primary" size="md" data-testid="dashboard-new-run-button" onClick={() => navigate('/generator')}>
                New run
              </Button>
            }
          />
          {/* UX2 — the retired "Last Run" tile lives on here as an honest header line. */}
          {dashboardStats.lastRun !== 'Never' && (
            <p className="mt-1 text-xs text-slate-500 dark:text-slate-400" data-testid="dashboard-last-activity">Last activity {dashboardStats.lastRun}</p>
          )}
          {/* UX11 — freshness line + live in-progress indicator, under the header. */}
          {lastLoadedAt !== null && (
            <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400" data-testid="dashboard-updated-at">
              Updated {formatUpdatedAgo()}
            </p>
          )}
          {runsInProgress > 0 && (
            <p className="mt-1 flex items-center gap-2 text-xs font-medium text-slate-500 dark:text-slate-400" data-testid="dashboard-in-progress">
              <span className="h-2 w-2 rounded-full bg-brand-primary animate-pulse" aria-hidden="true" />
              {runsInProgress} run{runsInProgress === 1 ? '' : 's'} in progress…
            </p>
          )}
        </div>
        </Reveal>

        {/* UX1 — "Needs attention" strip, always above the fold. The strip now
            ALWAYS renders: action chips when a verified count > 0 (each chip
            deep-links to the surface that owns the queue — the runs chip uses the
            same bucket predicate as the Runs board's "Needs you" chip, so landing
            rows == strip count), and a calm all-clear line when every count is
            zero. Counts still come from the full-list effects — never the slice.
            UX-R7 — each chip's icon carries its severity tint from the status
            tokens (review=amber, drift=blue, failed=red); the *-text variants are
            the accessible foreground tones (base amber on white fails 3:1). */}
        <Reveal delay={stagger(1)}>
        {(() => {
          const attentionChips = [
            awaitingReviewCount > 0 && { key: 'runs', testId: 'attention-chip-runs', count: awaitingReviewCount, label: 'Runs awaiting review', href: '/pipelines?status=awaiting_human', icon: <AlertTriangle size={16} className="text-status-escalated-text" aria-hidden="true" /> },
            openDriftCount > 0 && { key: 'drift', testId: 'attention-chip-drift', count: openDriftCount, label: 'Open drift events', href: '/drift?stage=needs-me', icon: <Radar size={16} className="text-status-info-text" aria-hidden="true" /> },
            awaitingApprovalCount > 0 && { key: 'awaiting-approval', testId: 'attention-chip-awaiting-approval', count: awaitingApprovalCount, label: 'Proposals awaiting approval', href: '/drift?stage=needs-me', icon: <ClipboardCheck size={16} className="text-status-escalated-text" aria-hidden="true" /> },
            failedDeploymentCount > 0 && { key: 'deployments', testId: 'attention-chip-deployments', count: failedDeploymentCount, label: 'Failed deployments', href: '/deployments', icon: <Box size={16} className="text-status-failed-text" aria-hidden="true" /> },
          ].filter(Boolean) as Array<{key:string;testId:string;count:number;label:string;href:string;icon:React.ReactNode}>;

          const showStrip = attentionChips.length > 0;
          return (
            <Card data-testid="needs-attention-strip" className={showStrip ? 'border-amber-200 bg-amber-50/60 dark:border-amber-900/40 dark:bg-amber-950/20 p-4 sm:p-5' : 'border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-800 p-4 sm:p-5'}>
              {showStrip ? (
                <>
                  <div className="flex items-center justify-between mb-3">
                    <h2 className="text-sm font-bold uppercase tracking-wider text-amber-700 dark:text-amber-400">Needs attention</h2>
                    <Link to="/drift" data-testid="view-all-drift-link" className="text-sm font-medium text-brand-primary hover:underline">View all -&gt;</Link>
                  </div>
                  <div className="flex flex-wrap gap-3">
                    {attentionChips.map(chip => (
                      <Link key={chip.key} to={chip.href} data-testid={chip.testId}
                        className="flex items-center gap-2 rounded-lg border border-amber-200 bg-white px-3 py-2 text-sm font-semibold text-slate-800 hover:shadow-sm transition dark:border-amber-900/40 dark:bg-slate-800 dark:text-slate-100">
                        {chip.icon}
                        <span className="font-bold">{chip.count}</span>
                        <span className="text-slate-600 dark:text-slate-300">{chip.label}</span>
                      </Link>
                    ))}
                  </div>
                </>
              ) : (
                <p className="text-sm font-medium text-slate-600 dark:text-slate-300" data-testid="attention-all-clear">All clear - nothing needs your attention</p>
              )}
            </Card>
          );
        })()}
        </Reveal>

        {/* UX3 — single primary CTA: appears only when the account verifiably has
            zero generations AND zero deployments (honest totals, not a display slice).
            Runs in HUMAN_REVIEW/IN_PROGRESS mean the user is past first-run. The
            loading guard prevents a flash of the CTA before counts settle. */}
        {!isLoadingGenerations && !isLoadingDeployments && generationTotal === 0 && deploymentTotal === 0 && (
          <Card data-testid="dashboard-first-generation-cta" className="p-5 border-brand-primary/20 bg-brand-primary/5 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
            <div>
              <h3 className="text-base font-bold text-slate-900 dark:text-slate-50">Run your first generation</h3>
              <p className="text-sm text-slate-600 dark:text-slate-400 mt-0.5">
                Describe the infrastructure you want and Iacgenie turns it into reviewable code.
              </p>
            </div>
            <Button variant="primary" size="md" onClick={() => navigate('generator')}>
              Start a generation
            </Button>
          </Card>
        )}

        {/* Summary Cards Grid — U1.7: every tile links somewhere real.
            · Generations -> the Runs board (the unified surface for generation work).
            · Deployments -> the deployments page.
            UX2: two doorways now — the old "Last Run" tile duplicated information;
            its value moved to the header "Last activity" line above, and each
            remaining tile carries honest trend context underneath. */}
        <Reveal delay={stagger(2)} className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4 md:gap-6">
          {/* generations ≡ runs: one workflow session IS one generation row */}
          <SummaryCard
            icon={<ICONS.GENERATOR size={20} />}
            title="Runs"
            value={dashboardStats.totalGenerations}
            href="/pipelines"
            delta={runsThisWeek !== runsPrevWeek ? { text: `${runsThisWeek - runsPrevWeek >= 0 ? '+' : ''}${runsThisWeek - runsPrevWeek} vs last wk`, positive: runsThisWeek >= runsPrevWeek } : null}
            spark={runsTrend}
            sub={runsThisWeek > 0 ? `+${runsThisWeek} this week` : undefined}
          />
          <SummaryCard
            icon={<ICONS.DEPLOYMENTS size={20} />}
            title="Deployments"
            value={dashboardStats.totalDeployments}
            href="/deployments"
            spark={deploymentsTrend}
            sub={isLoadingDeployments ? undefined : (lastDeploymentAt ? `last: ${formatRunDateStamp(lastDeploymentAt) || lastDeploymentAt.slice(0, 10)}` : 'none yet')}
          />
          <SummaryCard
            icon={<Radar size={20} />}
            title="Open Drift"
            value={openDriftCount}
            href="/drift"
            spark={new Array<number>(14).fill(openDriftCount)}
            sub="unresolved drift events"
          />
          <SummaryCard
            icon={<ICONS.CLOCK size={20} />}
            title="Avg Generation Time"
            value={avgGenerationSeconds === null ? '—' : `${Math.round(avgGenerationSeconds)}s`}
            spark={new Array<number>(14).fill(avgGenerationSeconds === null ? 0 : Math.max(1, Math.round(avgGenerationSeconds)))}
            sub={avgGenerationSeconds === null ? 'no completed runs yet' : 'mean of completed runs'}
          />
        </Reveal>

        {/* Full-width Activity Trend band — generations + deployments per day
            over the last 14 days, from the same full-list counts as the KPIs. */}
        <Reveal delay={stagger(3)}>
          <Card data-testid="activity-trend-card" className="w-full">
            <div className="mb-4">
              <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Activity Trend</h2>
              <p className="text-sm text-slate-500 dark:text-slate-400">Generations and deployments over time</p>
            </div>
            <ActivityTrendChart generations={runsTrend} deployments={deploymentsTrend} />
          </Card>
        </Reveal>

        {/* Main Content Grid */}
        <Reveal delay={stagger(4)} className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
          {/* Recent Generations Table */}
          <div className="lg:col-span-8">
            <Card padding="none">
              <div className="flex items-center justify-between p-4">
                <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Recent Runs</h2>
                <Link to="/pipelines" data-testid="view-all-runs-link" className="text-sm font-medium text-brand-primary hover:underline">View all -&gt;</Link>
              </div>
              {isLoadingGenerations ? (
                <div className="flex items-center justify-center py-8">
                  <div className="animate-pulse w-full">
                    <div className="h-6 bg-slate-200 dark:bg-slate-600 rounded mb-2 w-1/2 mx-auto" />
                    <div className="h-4 bg-slate-100 dark:bg-slate-600 rounded mb-2 w-3/4 mx-auto" />
                    <div className="h-4 bg-slate-100 dark:bg-slate-600 rounded mb-2 w-2/3 mx-auto" />
                  </div>
                </div>
              ) : errorGenerations ? (
                <div className="p-4 text-center text-red-600">
                  <p>{errorGenerations}</p>
                  <Button variant="secondary" size="sm" onClick={() => window.location.reload()}>Retry</Button>
                </div>
              ) : (
                <>
                <div className="hidden sm:block overflow-x-auto">
                  <table data-testid="recent-generations-table" className="min-w-full divide-y divide-slate-200 dark:divide-slate-600">
                    <thead className="bg-slate-50 dark:bg-slate-800/50">
                      <tr>
                        {/* U1.7 — OUTCOME FIRST: the eye lands on succeeded/failed/running
                            before it reads a prompt, and the timestamp sinks to muted detail. */}
                        <th scope="col" className="px-4 py-3 text-left text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wider">Outcome</th>
                        <th scope="col" className="px-4 py-3 text-left text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wider">Request</th>
                        <th scope="col" className="px-4 py-3 text-left text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wider">Details</th>
                        <th scope="col" className="relative px-4 py-3"><span className="sr-only">Actions</span></th>
                      </tr>
                    </thead>
                    <tbody className="bg-white dark:bg-slate-800 divide-y divide-slate-200 dark:divide-slate-600">
                      {recentGenerations.length === 0 ? (
                        <tr>
                          <td colSpan={4} className="px-4 py-3">
                            <EmptyState
                              icon={Sparkles}
                              title="No runs yet"
                              description="Describe the infrastructure you want and Iacgenie turns it into reviewable, deployable code."
                              actionLabel="Start your first run"
                              onAction={() => navigate('/generator')}
                              className="py-10"
                            />
                          </td>
                        </tr>
                      ) : (
                        recentGenerations.map(gen => {
                          const displayGen = convertGenerationToDisplay(gen);
                          // UX6 — state-matched actions. Same caveat as UX11 above:
                          // the generation domain's 'IN_PROGRESS' degrades to
                          // 'unknown' in the shared bucket predicate, so treat it
                          // as 'running' for the row action mapping.
                          const rawStatus = String(gen.status ?? '').trim().toUpperCase();
                          const bucket = rawStatus === 'IN_PROGRESS' ? 'running' : bucketFromRunStatus(rawStatus);
                          const isRetrying = retryingGenerationId === gen.id;
                          return (
                            <tr key={gen.id} data-testid={`recent-generation-row-${gen.id}`}>
                              <td className="px-4 py-3 whitespace-nowrap">
                                <Badge variant={getStatusVariant(displayGen.status)} className="normal-case">
                                  <span data-testid={`generation-status-badge-${gen.id}`}>{humanizeRunStatus(displayGen.status)}</span>
                                </Badge>
                              </td>
                              <td className="px-4 py-3">
                                <div className="text-sm font-medium text-slate-900 dark:text-slate-50 truncate max-w-xs" title={gen.prompt}>{truncateAtWordBoundary(gen.prompt)}</div>
                                <div className="text-xs text-slate-500 dark:text-slate-400 truncate max-w-xs font-mono" title={gen.id}>
                                  {gen.id.slice(0, 8)}...
                                </div>
                              </td>
                              <td className="px-4 py-3 whitespace-nowrap text-sm text-slate-500 dark:text-slate-400">
                                <div>{displayGen.timestamp}</div>
                                <div className="text-xs text-slate-500 dark:text-slate-400">
                                  {(displayGen.provider || '').toUpperCase()} · {displayGen.output}
                                </div>
                              </td>
                              <td className="px-4 py-3 whitespace-nowrap text-right text-sm font-medium">
                                <div className="flex items-center justify-end gap-2">
                                  {bucket === 'awaiting_human' && (
                                    <Button
                                      variant="secondary"
                                      size="sm"
                                      data-testid={`review-generation-button-${gen.id}`}
                                      onClick={() => navigate(runDetailPath(gen.id))}
                                    >
                                      Review
                                    </Button>
                                  )}
                                  {bucket === 'failed' && (
                                    <Button
                                      variant="secondary"
                                      size="sm"
                                      isLoading={isRetrying}
                                      data-testid={`retry-generation-button-${gen.id}`}
                                      onClick={() => { void handleRetryGeneration(gen); }}
                                    >
                                      {isRetrying ? 'Retrying…' : 'Retry'}
                                    </Button>
                                  )}
                                  {bucket === 'completed' && (
                                    <Button
                                      variant="secondary"
                                      size="sm"
                                      data-testid={`deploy-generation-button-${gen.id}`}
                                      onClick={() => navigate('/deployments')}
                                    >
                                      Deploy
                                    </Button>
                                  )}
                                  {bucket === 'running' && (
                                    <span
                                      className="text-xs text-slate-500 dark:text-slate-400"
                                      data-testid={`row-running-label-${gen.id}`}
                                    >
                                      Running…
                                    </span>
                                  )}
                                  <Button 
                                    variant="secondary" 
                                    size="sm"
                                    data-testid={`view-code-button-${gen.id}`}
                                    onClick={() => navigate(runDetailPath(gen.id))}
                                  >
                                    View
                                  </Button>
                                </div>
                              </td>
                            </tr>
                          );
                        })
                      )}
                    </tbody>
                  </table>
                </div>
                {/* UX13 — mobile stacked cards replace the table under `sm`.
                    jsdom ignores Tailwind `hidden`, so this list coexists with
                    the table in tests: every testid here is `mobile-`/card
                    prefixed to keep the desktop queries collision-free. */}
                <div className="sm:hidden" data-testid="recent-runs-mobile-list">
                  {recentGenerations.length === 0 ? (
                    <EmptyState
                      icon={Sparkles}
                      title="No runs yet"
                      description="Describe the infrastructure you want and Iacgenie turns it into reviewable, deployable code."
                      actionLabel="Start your first run"
                      onAction={() => navigate('/generator')}
                      className="py-10"
                    />
                  ) : (
                    <ul>
                      {recentGenerations.map(gen => {
                        const displayGen = convertGenerationToDisplay(gen);
                        // Same bucket caveat as the desktop rows above: treat
                        // the generation domain's 'IN_PROGRESS' as 'running'.
                        const rawStatus = String(gen.status ?? '').trim().toUpperCase();
                        const bucket = rawStatus === 'IN_PROGRESS' ? 'running' : bucketFromRunStatus(rawStatus);
                        const isRetrying = retryingGenerationId === gen.id;
                        return (
                          <li key={gen.id} data-testid={`recent-generation-card-${gen.id}`} className="p-4 space-y-3 border-b border-slate-100 dark:border-slate-700 last:border-b-0">
                            <div className="flex items-center justify-between gap-2">
                              <Badge variant={getStatusVariant(displayGen.status)} className="normal-case">
                                <span data-testid={`mobile-generation-status-badge-${gen.id}`}>{humanizeRunStatus(displayGen.status)}</span>
                              </Badge>
                              <span className="text-xs text-slate-500 dark:text-slate-400">{displayGen.timestamp}</span>
                            </div>
                            <div className="text-sm font-medium text-slate-900 dark:text-slate-50" title={gen.prompt}>{truncateAtWordBoundary(gen.prompt)}</div>
                            <div className="text-xs text-slate-500 dark:text-slate-400 font-mono" title={gen.id}>
                              {gen.id.slice(0, 8)}...
                            </div>
                            <div className="flex items-center gap-2 pt-1">
                              {bucket === 'awaiting_human' && (
                                <Button
                                  variant="secondary"
                                  size="sm"
                                  data-testid={`mobile-review-generation-button-${gen.id}`}
                                  onClick={() => navigate(runDetailPath(gen.id))}
                                >
                                  Review
                                </Button>
                              )}
                              {bucket === 'failed' && (
                                <Button
                                  variant="secondary"
                                  size="sm"
                                  isLoading={isRetrying}
                                  data-testid={`mobile-retry-generation-button-${gen.id}`}
                                  onClick={() => { void handleRetryGeneration(gen); }}
                                >
                                  {isRetrying ? 'Retrying…' : 'Retry'}
                                </Button>
                              )}
                              {bucket === 'completed' && (
                                <Button
                                  variant="secondary"
                                  size="sm"
                                  data-testid={`mobile-deploy-generation-button-${gen.id}`}
                                  onClick={() => navigate('/deployments')}
                                >
                                  Deploy
                                </Button>
                              )}
                              {bucket === 'running' && (
                                <span
                                  className="text-xs text-slate-500 dark:text-slate-400"
                                  data-testid={`mobile-row-running-label-${gen.id}`}
                                >
                                  Running…
                                </span>
                              )}
                              <Button
                                variant="secondary"
                                size="sm"
                                data-testid={`mobile-view-code-button-${gen.id}`}
                                onClick={() => navigate(runDetailPath(gen.id))}
                              >
                                View
                              </Button>
                            </div>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
                </>
              )}
            </Card>
          </div>
 
          {/* Side Column */}
          <div className="lg:col-span-4 space-y-6">
            {/* P3.1 — ONE billing surface: combined usage & plan card, or a single
                calm line when the subscription simply does not exist yet (404 is
                swallowed above — an absent setup, not a malfunction). */}
            {isLoadingBilling ? (
              <Card><div className="animate-pulse space-y-2"><div className="h-4 bg-slate-200 dark:bg-slate-600 rounded w-2/3" /><div className="h-10 bg-slate-100 dark:bg-slate-700 rounded" /></div></Card>
            ) : billingInfo ? (
              <Card data-testid="usage-plan-card">
                <div className="flex items-center justify-between mb-4">
                  <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Usage &amp; plan</h2>
                  <Badge variant="info">{currentPlan}</Badge>
                </div>
                {currentPlan === 'Free' && (
                  <div className="space-y-4">
                    <UsageBar label="Generations" current={generationsUsage.current} max={generationsUsage.limit} />
                    <UsageBar label="Deployments" current={deploymentsUsage.current} max={deploymentsUsage.limit} />
                  </div>
                )}
                <Button variant="secondary" size="sm" className="mt-4" data-testid="manage-billing-button" onClick={() => navigate('/settings/billing')}>
                  Manage billing
                </Button>
              </Card>
            ) : (
              <div data-testid="billing-empty-state" className="flex items-center justify-between gap-3 rounded-xl border border-dashed border-slate-200 dark:border-slate-700 px-4 py-3 text-sm text-slate-500 dark:text-slate-400">
                <span>Billing not set up for this project yet.</span>
                <button type="button" data-testid="manage-billing-link" className="font-semibold text-brand-primary hover:underline shrink-0" onClick={() => navigate('/settings/billing')}>
                  Manage billing
                </button>
              </div>
            )}
 
            {/* Upgrade to Pro — suppressed until a generation actually succeeded
                (unknown data hides it too: no fabricated success). */}
            {showBillingUpsell && (
            <Card data-testid="upgrade-card" className="border-orange-200 bg-orange-50/60 dark:border-orange-900/40 dark:bg-orange-950/20">
              <div className="flex items-center mb-4">
                {/* UX-R7 — house brand gradient (same stops as ui/BrandMark);
                    dark-aware because --color-brand-primary flips in .dark. */}
                <div className="p-2 rounded-full bg-gradient-to-br from-brand-primary to-amber-500 text-white"><ICONS.UPGRADE size={16} aria-hidden="true" /></div>
                <h2 className="ml-3 text-lg font-semibold text-slate-900 dark:text-slate-50">Unlock More Power</h2>
              </div>
              <p className="text-slate-600 dark:text-slate-400 mb-4">Upgrade to Pro for unlimited generations, advanced models, and priority support.</p>
              {/* UX-R7 — concrete value bullets. Claims mirror the line above
                  (nothing invented); they stay static because billingInfo can 404
                  while this card still shows (the upsell keys off generation
                  success only), so usage-derived copy would flicker in and out. */}
              <ul className="space-y-2 mb-5" data-testid="upgrade-value-bullets">
                {['Unlimited generations — no monthly caps', 'Advanced models for complex infrastructure', 'Priority support when you need it'].map(bullet => (
                  <li key={bullet} className="flex items-start gap-2 text-sm text-slate-700 dark:text-slate-300">
                    <Check size={16} className="mt-0.5 flex-shrink-0 text-brand-primary" aria-hidden="true" />
                    <span>{bullet}</span>
                  </li>
                ))}
              </ul>
              <Button variant="primary" size="md" data-testid="upgrade-pro-button" className="w-full" onClick={() => navigate('/settings/billing')}>Upgrade to Pro</Button>
            </Card>
            )}

            {/* Recent Deployments */}
            <Card>
              <div className="flex items-center justify-between mb-4">
                <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Recent Deployments</h2>
                <Link to="/deployments" data-testid="view-all-deployments-link" className="text-sm font-medium text-brand-primary hover:underline">View all -&gt;</Link>
              </div>
              {isLoadingDeployments ? (
                <div className="flex items-center justify-center py-8">
                  <div className="animate-pulse w-full">
                    <div className="h-6 bg-slate-200 dark:bg-slate-600 rounded mb-2 w-1/2 mx-auto" />
                    <div className="h-4 bg-slate-100 dark:bg-slate-600 rounded mb-2 w-3/4 mx-auto" />
                  </div>
                </div>
              ) : errorDeployments ? (
                <div className="p-4 text-center text-red-600">
                  <p>{errorDeployments}</p>
                  <Button variant="secondary" size="sm" onClick={() => window.location.reload()}>Retry</Button>
                </div>
              ) : recentDeployments.length === 0 ? (
                <div className="space-y-4" data-testid="deployments-ghost-empty">
                  <p className="text-sm text-slate-500 dark:text-slate-400">
                    Deployments appear here once a generation succeeds. Yours will look like this:
                  </p>
                  <ul className="space-y-4 opacity-40 select-none pointer-events-none" aria-hidden="true">
                    {[0, 1, 2].map(i => (
                      <li key={i} className="flex items-center justify-between" data-testid="deployment-ghost-row">
                        <div className="space-y-1.5">
                          <div className="h-3.5 w-40 rounded bg-slate-200 dark:bg-slate-600" />
                          <div className="h-3 w-24 rounded bg-slate-200 dark:bg-slate-600" />
                        </div>
                        <div className="h-6 w-20 rounded-full bg-slate-200 dark:bg-slate-600" />
                      </li>
                    ))}
                  </ul>
                  <Button variant="primary" size="md" data-testid="deployments-empty-cta" onClick={() => navigate('/generator')}>
                    Start a generation
                  </Button>
                </div>
              ) : (
                <ul className="space-y-4">
                  {recentDeployments.map(dep => {
                    const displayDep = convertDeploymentToDisplay(dep);
                    return (
                      <li key={dep.id} className="flex items-center justify-between">
                        <div>
                          <p className="flex items-center gap-2 text-sm font-medium text-slate-900 dark:text-slate-50">
                            <span data-testid={`deployment-provider-dot-${dep.id}`} className={`w-2 h-2 rounded-full flex-shrink-0 ${getProviderDotClass(dep.provider)}`} aria-hidden="true" />
                            {displayDep.projectName}
                          </p>
                          <p className="text-xs text-slate-500 dark:text-slate-400">{displayDep.timestamp}</p>
                        </div>
                        <Badge variant={getStatusVariant(displayDep.status)} className="normal-case">{humanizeRunStatus(displayDep.status)}</Badge>
                      </li>
                    );
                  })}
                </ul>
              )}
            </Card>
          </div>
        </Reveal>

        <FirstRunWizard isOpen={isWizardOpen} onClose={() => { markFirstRunCompleted(); setIsWizardOpen(false); }} />
      </div>
    </DashboardErrorBoundary>
  );
};

export default DashboardPage;