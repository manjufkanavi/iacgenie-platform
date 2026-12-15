// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import Card from '../ui/Card';
import Button from '../ui/Button';
import PageHeader from '../layout/PageHeader';
import { ChartCard } from '../ui/ChartCard';
import { Skeleton } from '../ui/Skeleton';
import toast from 'react-hot-toast';
import {
  AlertTriangle,
  BarChart3,
  Calendar,
  Cpu,
  FileDown,
  FileSpreadsheet,
  FileText,
  HelpCircle,
  TrendingUp,
} from 'lucide-react';
import { useProjectStore } from '../store/useProjectStore';
import { providerHex } from '../utils/providerColors'; // P2-2 — shared provider color language
import {
  ANALYTICS_PRESETS,
  DEFAULT_ANALYTICS_RANGE,
  describeWindow,
  fetchUsageAnalytics,
  formatAxisDay,
  isEmptyAnalytics,
  resolveAnalyticsWindow,
  rollingWindow,
  type AnalyticsRange,
  type DateWindow,
  type UsageAnalyticsPayload,
} from '../services/analyticsService';

/**
 * Usage Analytics (EVOLUTION-PLAN §5 U1.12).
 *
 * Honesty rules enforced here:
 *  - the window is ROLLING (default: last 30 days ending today) — no calendar
 *    literals survive in this file;
 *  - "nothing recorded yet" renders GUIDANCE with a door to the thing that
 *    creates data, never blank axes or a mysterious "0 of 0";
 *  - a failing service renders an ERROR card with a Retry that re-runs the
 *    request — visibly different from the empty state;
 *  - switching a preset refetches immediately.
 */

type AnalyticsStatus = 'loading' | 'ready' | 'error';

interface HoveredPoint {
  date: string;
  count: number;
}

/**
 * UX-R8 — categorical palette for the provider pie. The FIRST entry mirrors
 * --color-brand-primary (#c2410c); secondary series follow the shared
 * blue-500 / violet-500 / cyan-500 token family, extended with emerald-500 and
 * the red-500 the gradients terminate in. All hues clear ~3:1 against white
 * AND slate-900; names live in the legend + <title> so hue is never the only
 * channel.
 */
export const PIE_PALETTE = [
  '#c2410c', // brand primary (--color-brand-primary)
  '#3b82f6', // blue-500       (secondary series; GCP per P2-2 provider language)
  '#8b5cf6', // violet-500     (secondary series)
  '#06b6d4', // cyan-500       (secondary series)
  '#10b981', // emerald-500
  '#ef4444', // red-500        (gradient terminus already used on this page)
  // P2-2 — provider color language tokens so AWS/Azure slices wear the same
  // hue the rest of the platform gives them (see utils/providerColors.ts).
  '#f59e0b', // amber-500      (AWS)
  '#0ea5e9', // sky-500        (Azure)
] as const;

const UsageAnalyticsPage: React.FC = () => {
  const currentProjectId = useProjectStore((state) => state.currentProjectId);

  const [range, setRange] = useState<AnalyticsRange>(DEFAULT_ANALYTICS_RANGE);
  // Custom bounds START as the rolling default — never a hardcoded month.
  const [customWindow, setCustomWindow] = useState<DateWindow>(() => rollingWindow(30));
  const [payload, setPayload] = useState<UsageAnalyticsPayload | null>(null);
  const [status, setStatus] = useState<AnalyticsStatus>('loading');
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const [hoveredDataPoint, setHoveredDataPoint] = useState<HoveredPoint | null>(null);

  const navigate = useNavigate();
  const location = useLocation();

  // KPI drill-downs to the cost section land on /usage-analytics#cost — scroll
  // there when the hash arrives (the page may already be mounted).
  useEffect(() => {
    if (location.hash === '#cost') {
      document.getElementById('cost')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
    }
  }, [location]);

  const goToCostSection = useCallback(() => {
    navigate('/usage-analytics#cost');
    document.getElementById('cost')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
  }, [navigate]);

  const activeWindow = useMemo(
    () => resolveAnalyticsWindow(range, range === 'custom' ? customWindow : undefined),
    [range, customWindow],
  );

  const load = useCallback(async () => {
    if (!currentProjectId) {
      setStatus('ready');
      setPayload(null);
      return;
    }
    setStatus('loading');
    setErrorMessage(null);
    try {
      const data = await fetchUsageAnalytics({
        projectId: currentProjectId,
        range,
        window: range === 'custom' ? activeWindow : undefined,
      });
      setPayload(data);
      setStatus('ready');
    } catch (error: any) {
      setPayload(null);
      setErrorMessage(error?.message || 'We could not load your usage analytics.');
      setStatus('error');
    }
  }, [currentProjectId, range, activeWindow]);

  useEffect(() => {
    void load();
  }, [load, reloadToken]);

  const usageMetrics = payload?.usageMetrics ?? { totalGenerations: 0, totalDeployments: 0, successRate: 0 };
  const costMetrics = payload?.costMetrics ?? {
    currentMonthCost: 0,
    projectedEndOfMonthCost: 0,
    savingsVsLastMonth: 0,
  };
  const generationsOverTime = payload?.generationsOverTime ?? [];
  const deploymentsOverTime = payload?.deploymentsOverTime ?? [];
  const modelPerformance = payload?.modelPerformance ?? [];
  const cloudProviderDistribution = payload?.cloudProviderDistribution ?? [];

  const noDataYet = status === 'ready' && isEmptyAnalytics(payload);

  /** Builds a CSV from rows and downloads it via a blob URL. */
  const downloadCsv = useCallback((filename: string, rows: Array<Array<string | number>>) => {
    const csv = rows
      .map((row) => row.map((cell) => `"${String(cell).replace(/"/g, '""')}"`).join(','))
      .join('\n');
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.setAttribute('href', url);
    anchor.setAttribute('download', filename);
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
    toast.success('CSV downloaded.');
  }, []);

  const handleExport = (format: 'csv' | 'json') => {
    const reportData = {
      metrics: usageMetrics,
      cost: costMetrics,
      generations: generationsOverTime,
      deployments: deploymentsOverTime,
      cloudDistribution: cloudProviderDistribution,
      models: modelPerformance,
      exportedAt: new Date().toISOString(),
      range,
      window: activeWindow,
    };

    if (format === 'json') {
      const dataStr = 'data:text/json;charset=utf-8,' + encodeURIComponent(JSON.stringify(reportData, null, 2));
      const downloadAnchor = document.createElement('a');
      downloadAnchor.setAttribute('href', dataStr);
      downloadAnchor.setAttribute('download', `iacgenie-analytics-report-${range}.json`);
      document.body.appendChild(downloadAnchor);
      downloadAnchor.click();
      downloadAnchor.remove();
      toast.success('JSON report downloaded.');
    } else {
      let csvContent = 'data:text/csv;charset=utf-8,Category,Value\n';
      csvContent += `Window,${activeWindow.startDate}..${activeWindow.endDate}\n`;
      csvContent += `Total Generations,${usageMetrics.totalGenerations}\n`;
      csvContent += `Total Deployments,${usageMetrics.totalDeployments}\n`;
      csvContent += `Success Rate,${usageMetrics.successRate}%\n`;
      csvContent += `Current Month Cost,$${costMetrics.currentMonthCost}\n`;

      const dataStr = encodeURI(csvContent);
      const downloadAnchor = document.createElement('a');
      downloadAnchor.setAttribute('href', dataStr);
      downloadAnchor.setAttribute('download', `iacgenie-analytics-report-${range}.csv`);
      document.body.appendChild(downloadAnchor);
      downloadAnchor.click();
      downloadAnchor.remove();
      toast.success('CSV report downloaded.');
    }
  };

  // P2-4 — which data point every chart's crosshair should sit on. Hovering ANY
  // chart writes the hovered date into shared state; every other chart reads it
  // back and draws its own vertical line at the matching x-position.
  const hoveredDate = hoveredDataPoint?.date ?? null;
  const indexOfDate = (dates: string[]): number =>
    hoveredDate == null ? -1 : dates.findIndex((date) => date === hoveredDate);

  const renderSimpleBarChart = (data: UsageAnalyticsPayload['deploymentsOverTime'], maxValue: number) => {
    const crosshairIndex = indexOfDate(data.map((item) => item.date || ''));
    const crosshairX = ((crosshairIndex + 0.5) / Math.max(data.length, 1)) * 100;
    return (
    <div className="relative pt-6" data-testid="bar-chart-container">
      <div className="flex gap-2">
        {/* UX-R8 y-axis scale: window max on top, 0 floor below. Decorative —
            the bars and tooltips carry the real values. */}
        <div
          className="flex h-44 flex-col justify-between py-3 text-xs font-bold text-slate-500 dark:text-slate-400"
          aria-hidden="true"
        >
          <span>{maxValue}</span>
          <span>0</span>
        </div>
        <div className="relative flex h-44 flex-1 items-end justify-between gap-3 rounded-xl border border-slate-200 bg-slate-50 p-4 dark:border-slate-800 dark:bg-slate-900/60">
          {/* UX-R8 horizontal gridlines behind the bars */}
          <div className="pointer-events-none absolute inset-4 flex flex-col justify-between" aria-hidden="true" data-testid="bar-gridlines">
            {[0, 1, 2].map((line) => (
              <div key={line} className="border-t border-dashed border-slate-200 dark:border-slate-700" />
            ))}
          </div>
          {/* P2-4 — synchronized crosshair: shown whenever ANY chart on this page
              is hovered, at the same data point. */}
          {crosshairIndex >= 0 && (
            <svg
              className="pointer-events-none absolute inset-4 z-20 h-[calc(100%-2rem)] w-[calc(100%-2rem)]"
              viewBox="0 0 100 100"
              preserveAspectRatio="none"
              aria-hidden="true"
              data-testid="bar-chart-crosshair"
            >
              <line
                x1={crosshairX}
                y1="0"
                x2={crosshairX}
                y2="100"
                className="stroke-slate-300 dark:stroke-slate-600"
                strokeWidth={1}
                strokeDasharray="4 2"
                vectorEffect="non-scaling-stroke"
              />
            </svg>
          )}
          {data.map((item, index) => {
            const heightPercentage = maxValue > 0 ? (item.count / maxValue) * 100 : 0;
            return (
              <div
                key={item.date || index}
                className="group relative z-10 flex flex-1 flex-col items-center gap-2"
                title={`${item.count} deployments`}
                onMouseEnter={() => setHoveredDataPoint(item)}
                onMouseLeave={() => setHoveredDataPoint(null)}
              >
                <div className="pointer-events-none absolute -top-12 scale-0 rounded border border-slate-700 bg-slate-800 px-2 py-1 text-xs font-bold text-white shadow-lg transition group-hover:scale-100">
                  {item.count} deployments
                </div>
                <div
                  className="w-full rounded-t-lg bg-gradient-to-t from-brand-primary to-red-500 transition-all duration-300"
                  style={{ height: `${Math.max(heightPercentage, 2)}%` }}
                />
                <span className="text-xs font-bold text-slate-500 dark:text-slate-400">{formatAxisDay(item.date)}</span>
              </div>
            );
          })}
        </div>
      </div>
    </div>
    );
  };

  const renderSimpleLineChart = (data: UsageAnalyticsPayload['generationsOverTime']) => {
    const maxValue = Math.max(...data.map((point) => point.count), 1);
    // P2-4 — the crosshair index for this chart, read from the shared hover state.
    const crosshairIndex = indexOfDate(data.map((item) => item.date || ''));
    const denominator = Math.max(data.length - 1, 1);
    const coords = data.map((item, index) => ({
      x: (index / denominator) * 100,
      y: 100 - (item.count / maxValue) * 100,
      count: item.count,
    }));
    const points = coords.map(({ x, y }) => `${x},${y}`).join(' ');
    const last = coords[coords.length - 1];
    const areaPoints = `${coords[0].x},100 ${points} ${last.x},100`;
    // Clamp the value bubble inside the plot so 1-point series / edge values
    // never spill outside the card.
    const labelLeft = Math.min(Math.max(last.x, 8), 92);
    const labelTop = Math.min(Math.max(last.y, 10), 90);

    return (
      <div className="relative pt-6" data-testid="line-chart-container">
        <div className="relative h-44 rounded-xl border border-slate-200 bg-slate-50 p-4 dark:border-slate-800 dark:bg-slate-900/60">
          {/* P2-4 — mouse X drives the shared hover state; every other chart's
              crosshair follows this data point. */}
          <div
            className="relative h-32 w-full cursor-crosshair"
            onMouseMove={(event) => {
              if (data.length === 0) return;
              const rect = event.currentTarget.getBoundingClientRect();
              const fraction = Math.min(Math.max((event.clientX - rect.left) / rect.width, 0), 1);
              const index = Math.round(fraction * Math.max(data.length - 1, 0));
              setHoveredDataPoint(data[index] ?? null);
            }}
            onMouseLeave={() => setHoveredDataPoint(null)}
          >
            <svg className="h-32 w-full" viewBox="0 0 100 100" preserveAspectRatio="none" role="img" aria-label="Generations over time">
              <line x1="0" y1="25" x2="100" y2="25" className="stroke-slate-300 dark:stroke-slate-600" strokeWidth="0.5" strokeDasharray="2" />
              <line x1="0" y1="50" x2="100" y2="50" className="stroke-slate-300 dark:stroke-slate-600" strokeWidth="0.5" strokeDasharray="2" />
              <line x1="0" y1="75" x2="100" y2="75" className="stroke-slate-300 dark:stroke-slate-600" strokeWidth="0.5" strokeDasharray="2" />
              {/* P2-4 — synchronized vertical crosshair at the hovered data point. */}
              {crosshairIndex >= 0 && (
                <line
                  data-testid="line-chart-crosshair"
                  x1={(crosshairIndex / Math.max(data.length - 1, 1)) * 100}
                  y1="0"
                  x2={(crosshairIndex / Math.max(data.length - 1, 1)) * 100}
                  y2="100"
                  className="stroke-slate-300 dark:stroke-slate-600"
                  strokeWidth={1}
                  strokeDasharray="4 2"
                  vectorEffect="non-scaling-stroke"
                />
              )}
              <defs>
                <linearGradient id="brand-grad" x1="0%" y1="0%" x2="100%" y2="0%">
                  <stop offset="0%" stopColor="var(--color-brand-primary)" />
                  <stop offset="100%" stopColor="#ef4444" />
                </linearGradient>
                {/* UX-R8 area fill — brand token, fades to transparent downward;
                    the CSS var flips automatically in dark mode. */}
                <linearGradient id="line-area-grad" x1="0%" y1="0%" x2="0%" y2="100%">
                  <stop offset="0%" stopColor="var(--color-brand-primary)" stopOpacity="0.28" />
                  <stop offset="100%" stopColor="var(--color-brand-primary)" stopOpacity="0" />
                </linearGradient>
              </defs>
              <polygon data-testid="line-area-fill" points={areaPoints} fill="url(#line-area-grad)" className="chart-area-in" />
              <polyline
                data-testid="line-stroke"
                className="chart-draw-line"
                pathLength={1}
                fill="none"
                stroke="url(#brand-grad)"
                strokeWidth="2.5"
                points={points}
              />
            </svg>
            {/* UX-R8 last-point value label (HTML overlay — the stretched viewBox
                would distort SVG text). Fades in after the draw-in lands. */}
            <span
              data-testid="line-last-value"
              className="chart-label-in pointer-events-none absolute z-10 -translate-x-1/2 -translate-y-1/2 whitespace-nowrap rounded-md border border-slate-200 bg-white px-1.5 py-0.5 text-xs font-black text-slate-800 shadow-sm dark:border-slate-600 dark:bg-slate-800 dark:text-slate-100"
              style={{ left: `${labelLeft}%`, top: `${labelTop}%` }}
            >
              {last.count}
            </span>
          </div>
          <div className="mt-2 flex justify-between px-1">
            {data.map((item, index) => (
              <span key={item.date || index} className="text-xs font-bold text-slate-500 dark:text-slate-400">
                {formatAxisDay(item.date)}
              </span>
            ))}
          </div>
        </div>
      </div>
    );
  };

  const renderPieChart = (data: UsageAnalyticsPayload['cloudProviderDistribution']) => {
    let cumulativeAngle = 0;

    return (
      <div className="flex flex-col items-center justify-around gap-6 md:flex-row" data-testid="pie-chart-container">
        <svg width="180" height="180" viewBox="0 0 160 160" className="filter drop-shadow-md" role="img" aria-label="Cloud provider distribution">
          {data.map((item, index) => {
            const angle = (item.percentage / 100) * 360;
            const x = 80 + 70 * Math.cos((cumulativeAngle * Math.PI) / 180);
            const y = 80 + 70 * Math.sin((cumulativeAngle * Math.PI) / 180);
            const x2 = 80 + 70 * Math.cos(((cumulativeAngle + angle) * Math.PI) / 180);
            const y2 = 80 + 70 * Math.sin(((cumulativeAngle + angle) * Math.PI) / 180);
            const largeArcFlag = item.percentage > 50 ? 1 : 0;
            const pathData = [
              'M 80 80',
              `A 70 70 0 ${largeArcFlag} 1 ${x} ${y}`,
              'L 80 80',
              `A 70 70 0 ${largeArcFlag} 1 ${x2} ${y2}`,
              'Z',
            ].join(' ');
            cumulativeAngle += angle;
            return (
              <path
                key={item.provider || index}
                d={pathData}
                fill={providerHex(item.provider) ?? PIE_PALETTE[index % PIE_PALETTE.length]}
                className="pie-slice transition-all duration-300 hover:opacity-80"
                style={{ '--slice-index': index } as React.CSSProperties}
              >
                <title>{`${item.provider}: ${item.percentage}%`}</title>
              </path>
            );
          })}
          <circle cx="80" cy="80" r="42" className="fill-white dark:fill-slate-900" />
        </svg>

        <div className="w-full space-y-3.5 md:w-auto">
          {data.map((item, index) => (
            <div
              key={item.provider || index}
              className="flex items-center justify-between gap-4 rounded-xl border border-slate-100 bg-slate-50 p-3 dark:border-slate-600 dark:bg-slate-700/50"
            >
              <div className="flex items-center gap-2">
                {/* P2-2 — legend swatch mirrors the slice: same provider hue. */}
                <div
                  className="h-3.5 w-3.5 rounded-md"
                  style={{ backgroundColor: providerHex(item.provider) ?? PIE_PALETTE[index % PIE_PALETTE.length] }}
                />
                <span className="text-sm font-bold text-slate-700 dark:text-slate-200">{item.provider}</span>
              </div>
              <span className="text-sm font-black text-slate-900 dark:text-slate-50">{item.percentage}%</span>
            </div>
          ))}
        </div>
      </div>
    );
  };

  /** Small icon button that downloads one chart's data as CSV via blob URL. */
  const ChartExportButton: React.FC<{
    label: string;
    testId: string;
    filename: string;
    rows: Array<Array<string | number>>;
  }> = ({ label, testId, filename, rows }) => (
    <button
      type="button"
      title="Export as CSV"
      aria-label={`Export ${label} as CSV`}
      data-testid={testId}
      onClick={() => downloadCsv(filename, rows)}
      className="rounded-lg p-2 text-slate-400 transition hover:bg-slate-100 hover:text-slate-600 dark:hover:bg-slate-700 dark:hover:text-slate-300"
    >
      <FileDown className="h-4 w-4" aria-hidden="true" />
    </button>
  );

  /** Small inline note used whenever ONE panel has nothing to draw. */
  const PanelEmptyNote: React.FC<{ subject: string }> = ({ subject }) => (
    <div
      data-testid={`panel-empty-${subject.toLowerCase().replace(/\s+/g, '-')}`}
      className="flex flex-col items-start gap-2 rounded-xl border border-dashed border-slate-300 p-6 text-left dark:border-slate-700 sm:flex-row sm:items-center sm:justify-between"
    >
      <p className="text-sm text-slate-600 dark:text-slate-300">
        No {subject} yet — generate or deploy something and this chart fills in.
      </p>
      <Link
        to="/generator"
        className="min-h-[44px] inline-flex items-center rounded-lg border border-brand-primary px-4 text-sm font-semibold text-brand-primary hover:bg-brand-primary/5"
      >
        Open Generator
      </Link>
    </div>
  );

  return (
    <div className="max-w-7xl mx-auto px-4 py-6" data-testid="usage-analytics-page">
      <PageHeader
        title="Usage Analytics"
        subtitle={`Rolling window · ${describeWindow(activeWindow)}. Resource utilisation, model reliability and spend.`}
        actions={
          <div className="flex flex-wrap items-center gap-3">
            {/* Segmented period control — pill button group wired to the same
                `range` state as the select beside it. */}
            <div
              className="inline-flex divide-x divide-slate-200 overflow-hidden rounded-lg border border-slate-200 dark:divide-slate-700 dark:border-slate-700"
              role="group"
              aria-label="Time range"
              data-testid="range-pill-group"
            >
              {([
                { value: '7d', label: '7d' },
                { value: '30d', label: '30d' },
                { value: '90d', label: '90d' },
                { value: 'custom', label: 'Custom' },
              ] as const).map((option) => {
                const active = range === option.value;
                return (
                  <button
                    key={option.value}
                    type="button"
                    data-testid={`range-pill-${option.value}`}
                    aria-pressed={active}
                    onClick={() => setRange(option.value)}
                    className={
                      'px-3 py-1.5 text-xs font-bold transition-colors ' +
                      (active
                        ? 'bg-brand-primary text-white'
                        : 'bg-white text-slate-600 hover:bg-slate-50 dark:bg-slate-800 dark:text-slate-400 dark:hover:bg-slate-700')
                    }
                  >
                    {option.label}
                  </button>
                );
              })}
            </div>

            <div className="flex items-center gap-2 rounded-xl border border-slate-200 bg-white p-2 shadow-sm dark:border-slate-600 dark:bg-slate-800">
              <Calendar className="w-4 h-4 text-brand-primary" aria-hidden="true" />
              <label htmlFor="date-range-select" className="sr-only">
                Date range
              </label>
              <select
                id="date-range-select"
                data-testid="date-range-select"
                value={range}
                onChange={(event) => setRange(event.target.value as AnalyticsRange)}
                className="min-h-[44px] bg-transparent text-xs font-bold text-slate-700 focus:outline-none dark:text-slate-200 sm:min-h-0"
              >
                {ANALYTICS_PRESETS.map((preset) => (
                  <option key={preset.value} value={preset.value}>
                    {preset.label}
                  </option>
                ))}
                <option value="custom">Custom range…</option>
              </select>
            </div>

            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => handleExport('csv')}
                className="flex min-h-[44px] items-center gap-1 rounded-xl border border-slate-200 bg-slate-50 px-3.5 text-xs font-bold uppercase tracking-wider text-slate-700 shadow-sm hover:bg-slate-100 dark:border-slate-600 dark:bg-slate-700/50 dark:text-slate-200 sm:min-h-0"
                data-testid="export-csv-button"
              >
                <FileSpreadsheet className="w-4 h-4 text-emerald-500" aria-hidden="true" />
                CSV
              </button>
              <button
                type="button"
                onClick={() => handleExport('json')}
                className="flex min-h-[44px] items-center gap-1 rounded-xl border border-slate-200 bg-slate-50 px-3.5 text-xs font-bold uppercase tracking-wider text-slate-700 shadow-sm hover:bg-slate-100 dark:border-slate-600 dark:bg-slate-700/50 dark:text-slate-200 sm:min-h-0"
                data-testid="export-json-button"
              >
                <FileText className="w-4 h-4 text-blue-500" aria-hidden="true" />
                JSON
              </button>
            </div>
          </div>
        }
      />

      {range === 'custom' && (
        <Card className="mb-6 rounded-xl border border-brand-primary/20 bg-brand-primary/5 p-4" data-testid="custom-date-inputs">
          <div className="flex flex-col items-stretch gap-4 sm:flex-row sm:items-end">
            <div className="flex w-full flex-col gap-1">
              <label htmlFor="custom-start" className="text-xs font-black uppercase tracking-wider text-slate-500 dark:text-slate-400">
                Start date
              </label>
              <input
                id="custom-start"
                type="date"
                value={customWindow.startDate}
                max={customWindow.endDate}
                onChange={(event) => setCustomWindow((prev) => ({ ...prev, startDate: event.target.value }))}
                className="min-h-[44px] rounded-xl border border-slate-200 bg-white p-2.5 text-xs font-bold focus:ring-brand-primary dark:border-slate-600 dark:bg-slate-800 sm:min-h-0"
              />
            </div>
            <div className="flex w-full flex-col gap-1">
              <label htmlFor="custom-end" className="text-xs font-black uppercase tracking-wider text-slate-500 dark:text-slate-400">
                End date
              </label>
              <input
                id="custom-end"
                type="date"
                value={customWindow.endDate}
                min={customWindow.startDate}
                onChange={(event) => setCustomWindow((prev) => ({ ...prev, endDate: event.target.value }))}
                className="min-h-[44px] rounded-xl border border-slate-200 bg-white p-2.5 text-xs font-bold focus:ring-brand-primary dark:border-slate-600 dark:bg-slate-800 sm:min-h-0"
              />
            </div>
          </div>
        </Card>
      )}

      {/* ── ERROR: the service failed. Distinct from "no data yet". ─────────── */}
      {status === 'error' && (
        <Card
          className="mb-8 border-red-200 bg-red-50 p-6 dark:border-red-900/60 dark:bg-red-950/30"
          data-testid="analytics-error-state"
        >
          <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex items-start gap-3">
              <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-red-600" aria-hidden="true" />
              <div>
                <h2 className="font-semibold text-red-800 dark:text-red-200">Usage analytics unavailable</h2>
                <p className="mt-1 text-sm text-red-700 dark:text-red-300">{errorMessage}</p>
                <p className="mt-1 text-xs text-red-600/80 dark:text-red-400/80">
                  This is a connection problem, not a lack of activity — your runs are unaffected.
                </p>
              </div>
            </div>
            <Button variant="secondary" onClick={() => setReloadToken((token) => token + 1)} data-testid="analytics-retry">
              Retry
            </Button>
          </div>
        </Card>
      )}

      {/* ── EMPTY: nothing recorded yet — say so and open the door. ─────────── */}
      {noDataYet && (
        <Card className="mb-8 p-10 text-center" data-testid="analytics-empty-state">
          <h2 className="text-xl font-bold text-slate-900 dark:text-slate-50">No usage data yet</h2>
          <p className="mx-auto mt-2 max-w-xl text-sm text-slate-600 dark:text-slate-300">
            Nothing has happened in the last {range === 'custom' ? 'selected period' : range.replace('d', ' days')}.
            Generate infrastructure or run a deployment and this dashboard starts telling your story.
          </p>
          <div className="mt-6 flex flex-col items-center justify-center gap-3 sm:flex-row">
            <Link
              to="/generator"
              className="inline-flex min-h-[44px] items-center justify-center rounded-lg bg-brand-primary px-5 text-sm font-semibold text-white hover:bg-brand-primary-hover"
              data-testid="analytics-empty-generator-link"
            >
              Create a generation
            </Link>
            <Link
              to="/pipelines"
              className="inline-flex min-h-[44px] items-center justify-center rounded-lg border border-slate-300 px-5 text-sm font-semibold text-slate-700 hover:bg-slate-50 dark:border-slate-600 dark:text-slate-200 dark:hover:bg-slate-800"
              data-testid="analytics-empty-runs-link"
            >
              Browse runs
            </Link>
          </div>
        </Card>
      )}

      {status === 'loading' && (
        <div className="mb-8" data-testid="analytics-loading" role="status" aria-live="polite">
          <span className="sr-only">Loading usage analytics…</span>
          <div className="mb-8 grid grid-cols-1 gap-6 sm:grid-cols-2 lg:grid-cols-4" aria-hidden="true">
            {[0, 1, 2, 3].map((tile) => (
              <div key={tile} className="rounded-lg border border-gray-200 bg-white p-6 dark:border-slate-700 dark:bg-slate-800">
                <Skeleton className="h-4 w-24" />
                <Skeleton className="mt-3 h-8 w-16" />
                <Skeleton className="mt-2 h-3 w-28" />
              </div>
            ))}
          </div>
          <div className="grid grid-cols-1 gap-8 lg:grid-cols-2" aria-hidden="true">
            {[0, 1].map((chart) => (
              <div key={chart} className="rounded-xl border border-slate-100 p-6 shadow-md dark:border-slate-600">
                <Skeleton className="h-4 w-40" />
                <Skeleton className="mt-4 h-32 w-full" />
              </div>
            ))}
          </div>
        </div>
      )}

      {status === 'ready' && !noDataYet && (
        <>
          {/* Summary metric tiles */}
          <div className="mb-8 grid grid-cols-1 gap-6 sm:grid-cols-2 lg:grid-cols-4">
            <ChartCard
              title="Total Generations"
              value={usageMetrics.totalGenerations}
              subtitle="in this window"
              onClick={() => navigate('/pipelines')}
              ariaLabel="View generations on the pipelines runs board"
            />
            <ChartCard
              title="Deployments"
              value={usageMetrics.totalDeployments}
              subtitle="in this window"
              onClick={() => navigate('/deployments')}
              ariaLabel="View deployments"
            />
            <ChartCard
              title="Success rate"
              value={`${usageMetrics.successRate}%`}
              subtitle="of completed runs"
              onClick={() => navigate('/pipelines')}
              ariaLabel="View run success on the pipelines runs board"
            />
            <ChartCard
              title="Current month spend"
              value={`$${costMetrics.currentMonthCost.toFixed(2)}`}
              subtitle="this month"
              onClick={goToCostSection}
              ariaLabel="View cost details in the cost section"
            />
          </div>

          {/* Charts */}
          <div className="mb-8 grid grid-cols-1 gap-8 lg:grid-cols-2">
            <Card className="border border-slate-100 p-6 shadow-md dark:border-slate-600">
              <div className="mb-4 flex items-center justify-between">
                <h3 className="flex items-center gap-2 text-sm font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  <TrendingUp className="h-4 w-4 text-brand-primary" aria-hidden="true" />
                  Generations timeline
                </h3>
                <div className="flex items-center gap-1">
                  {hoveredDataPoint && (
                    <span className="rounded bg-brand-primary/10 px-2 py-0.5 text-xs font-bold text-brand-primary">
                      {hoveredDataPoint.count} generations
                    </span>
                  )}
                  <ChartExportButton
                    label="Generations timeline"
                    testId="export-generations-csv"
                    filename={`usage-analytics-generations-${range}.csv`}
                    rows={[
                      ['Date', 'Generations'],
                      ...generationsOverTime.map((point) => [point.date, point.count] as Array<string | number>),
                    ]}
                  />
                </div>
              </div>
              {generationsOverTime.length > 0 ? (
                renderSimpleLineChart(generationsOverTime)
              ) : (
                <PanelEmptyNote subject="Generations" />
              )}
            </Card>

            <Card className="border border-slate-100 p-6 shadow-md dark:border-slate-600">
              <div className="mb-4 flex items-center justify-between">
                <h3 className="flex items-center gap-2 text-sm font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  <BarChart3 className="h-4 w-4 text-brand-primary" aria-hidden="true" />
                  Deployments volume
                </h3>
                <ChartExportButton
                  label="Deployments volume"
                  testId="export-deployments-csv"
                  filename={`usage-analytics-deployments-${range}.csv`}
                  rows={[
                    ['Date', 'Deployments'],
                    ...deploymentsOverTime.map((point) => [point.date, point.count] as Array<string | number>),
                  ]}
                />
              </div>
              {deploymentsOverTime.length > 0 ? (
                renderSimpleBarChart(deploymentsOverTime, Math.max(...deploymentsOverTime.map((d) => d.count), 1))
              ) : (
                <PanelEmptyNote subject="Deployments" />
              )}
            </Card>
          </div>

          {/* Model reliability + provider split */}
          <div className="mb-8 grid grid-cols-1 gap-8 lg:grid-cols-2">
            <Card className="border border-slate-100 p-6 shadow-md dark:border-slate-600">
              <div className="mb-5 flex items-center justify-between">
                <h3 className="flex items-center gap-2 text-sm font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  <Cpu className="h-4 w-4 text-brand-primary" aria-hidden="true" />
                  Model reliability
                </h3>
                <ChartExportButton
                  label="Model reliability"
                  testId="export-models-csv"
                  filename={`usage-analytics-models-${range}.csv`}
                  rows={[
                    ['Model', 'Provider', 'Success rate (%)'],
                    ...modelPerformance.map((model) => [model.modelName, model.provider, model.successRate] as Array<string | number>),
                  ]}
                />
              </div>
              {modelPerformance.length > 0 ? (
                <div className="space-y-4">
                  {modelPerformance.map((model, index) => (
                    <div
                      key={`${model.modelName}-${index}`}
                      className="flex items-center justify-between gap-4 rounded-xl border border-slate-100 bg-slate-50 p-3 dark:border-slate-600 dark:bg-slate-700/50"
                    >
                      <div className="w-1/3">
                        <span className="text-xs font-bold uppercase tracking-wider text-slate-800 dark:text-slate-100">
                          {model.modelName}
                        </span>
                        <p className="text-xs font-semibold text-slate-500 dark:text-slate-400">{model.provider}</p>
                      </div>
                      <div className="flex-1">
                        <div className="h-2.5 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-700">
                          <div
                            className="h-2.5 rounded-full bg-gradient-to-r from-brand-primary to-red-500 transition-all"
                            style={{ width: `${model.successRate}%` }}
                          />
                        </div>
                      </div>
                      <div className="w-24 text-right">
                        <span className="text-xs font-extrabold text-brand-primary">{model.successRate}% success</span>
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <PanelEmptyNote subject="Model telemetry" />
              )}
            </Card>

            <Card className="border border-slate-100 p-6 shadow-md dark:border-slate-600">
              <div className="mb-5 flex items-center justify-between">
                <h3 className="flex items-center gap-2 text-sm font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  <HelpCircle className="h-4 w-4 text-brand-primary" aria-hidden="true" />
                  Cloud provider distribution
                </h3>
                <ChartExportButton
                  label="Cloud provider distribution"
                  testId="export-providers-csv"
                  filename={`usage-analytics-providers-${range}.csv`}
                  rows={[
                    ['Provider', 'Share (%)'],
                    ...cloudProviderDistribution.map((slice) => [slice.provider, slice.percentage] as Array<string | number>),
                  ]}
                />
              </div>
              {cloudProviderDistribution.length > 0 ? (
                renderPieChart(cloudProviderDistribution)
              ) : (
                <PanelEmptyNote subject="Provider splits" />
              )}
            </Card>
          </div>

          {/* Cost summaries */}
          <div id="cost" className="grid scroll-mt-24 grid-cols-1 gap-8 md:grid-cols-2">
            <Card className="flex h-56 flex-col justify-between border border-slate-100 p-6 shadow-md dark:border-slate-600">
              <div>
                <h3 className="mb-3 text-sm font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400">Cost summary</h3>
                <p className="text-xs font-semibold text-slate-500 dark:text-slate-400">Spending for the active project.</p>
              </div>
              <div className="space-y-3">
                <div className="flex items-center justify-between text-sm">
                  <span className="font-semibold text-slate-500 dark:text-slate-400">Current month spend</span>
                  <span className="font-extrabold text-slate-900 dark:text-slate-50">${costMetrics.currentMonthCost.toFixed(2)}</span>
                </div>
                <div className="flex items-center justify-between text-sm">
                  <span className="font-semibold text-slate-500 dark:text-slate-400">Projected end of month</span>
                  <span className="font-extrabold text-slate-700 dark:text-slate-200">
                    ${costMetrics.projectedEndOfMonthCost.toFixed(2)}
                  </span>
                </div>
                <div className="flex items-center justify-between text-sm">
                  <span className="font-semibold text-slate-500 dark:text-slate-400">Savings vs last month</span>
                  <span className="font-extrabold text-green-600">{costMetrics.savingsVsLastMonth}%</span>
                </div>
              </div>
            </Card>

            <Card className="flex h-56 flex-col justify-between bg-slate-900 p-6 text-white shadow-md">
              <div>
                <h3 className="mb-1 text-sm font-bold uppercase tracking-wider text-slate-400">Forecast</h3>
                <p className="text-xs font-semibold text-slate-500 dark:text-slate-400">Projected spend over the next 30 days.</p>
              </div>
              <div className="text-center">
                <div className="bg-gradient-to-r from-brand-primary to-red-500 bg-clip-text text-4xl font-black text-transparent">
                  ${costMetrics.projectedEndOfMonthCost.toFixed(2)}
                </div>
                <p className="mt-1 text-xs font-extrabold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                  Projected end of month spend
                </p>
              </div>
            </Card>
          </div>
        </>
      )}
    </div>
  );
};

export default UsageAnalyticsPage;
export { UsageAnalyticsPage };
