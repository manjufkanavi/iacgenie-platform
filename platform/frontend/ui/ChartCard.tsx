// SPDX-License-Identifier: MPL-2.0
import React from 'react';

interface ChartCardProps {
  title: string;
  value?: number | string;
  subtitle?: string;
  trend?: 'up' | 'down' | 'neutral';
  trendValue?: number; // percentage
  /** Optional footnote slot — tiles can stand alone. */
  children?: React.ReactNode;
  /** Drill-down: when provided the tile becomes a clickable button. */
  onClick?: () => void;
  /** Accessible description of the drill-down destination. */
  ariaLabel?: string;
}

export const ChartCard: React.FC<ChartCardProps> = ({
  title,
  value,
  subtitle,
  trend,
  trendValue,
  children,
  onClick,
  ariaLabel,
}) => {
  const getTrendColor = () => {
    if (trend === 'up') return 'text-green-600';
    if (trend === 'down') return 'text-red-600';
    return 'text-gray-500';
  };

  const getTrendIcon = () => {
    if (trend === 'up') return '▲';
    if (trend === 'down') return '▼';
    return '→';
  };

  const interactive = typeof onClick === 'function';
  const baseClass = interactive
    ? 'block w-full cursor-pointer rounded-lg border border-gray-200 bg-white p-6 text-left transition hover:bg-slate-50 dark:hover:bg-slate-800/50 focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary'
    : 'rounded-lg border border-gray-200 bg-white p-6';

  const inner = (
    <>
      <div className="flex items-start justify-between mb-4">
        <div>
          <h3 className="text-sm font-semibold text-gray-700">{title}</h3>
          {value !== undefined && (
            <div className="mt-2">
              <span className="text-3xl font-bold text-gray-900">{value}</span>
              {subtitle && (
                <p className="text-sm text-gray-500 mt-1">{subtitle}</p>
              )}
            </div>
          )}
        </div>
        {trendValue !== undefined && (
          <div className={`flex items-center gap-1 text-sm font-medium ${getTrendColor()}`}>
            <span>{getTrendIcon()}</span>
            <span>{Math.abs(trendValue)}%</span>
          </div>
        )}
      </div>

      {children}
    </>
  );

  if (interactive) {
    return (
      <button type="button" onClick={onClick} aria-label={ariaLabel} className={baseClass}>
        {inner}
      </button>
    );
  }

  return <div className={baseClass}>{inner}</div>;
};

export default ChartCard;
