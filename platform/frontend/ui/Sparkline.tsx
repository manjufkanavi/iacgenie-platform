// SPDX-License-Identifier: MPL-2.0
import React, { useEffect, useState } from 'react';

export interface SparklineProps {
  /** Data points, oldest first. An empty/short array renders nothing (or a flat line). */
  data: number[];
  /** Stroke color. Defaults to the house brand token so tiles stay on-palette. */
  color?: string;
  /** Rendered height in px (the polyline is inset by 1px top/bottom). */
  height?: number;
  /** Rendered width in px. */
  width?: number;
  /** Extra classes applied to the <svg>. */
  className?: string;
}

/**
 * Tiny inline trend sparkline (dashboard KPI tiles).
 *
 * Pure SVG <polyline>: stroke only, no fill, strokeWidth 1.5. The line draws
 * itself on mount via a strokeDasharray/strokeDashoffset CSS transition; if the
 * environment has no transitions (reduced motion, bare jsdom) the final state
 * is still correct because the offset simply lands at 0.
 */
const Sparkline: React.FC<SparklineProps> = ({
  data,
  color = 'var(--color-brand-primary)',
  height = 20,
  width = 60,
  className,
}) => {
  // Flip AFTER first paint so the dash-offset transition actually runs.
  const [drawn, setDrawn] = useState(false);
  useEffect(() => {
    const id = requestAnimationFrame(() => setDrawn(true));
    return () => cancelAnimationFrame(id);
  }, []);

  if (!Array.isArray(data) || data.length === 0) return null;

  const max = Math.max(...data);
  const min = Math.min(...data);
  const range = max - min || 1; // flat series -> centered flat line
  const stepX = data.length > 1 ? width / (data.length - 1) : width;
  const points = data
    .map((value, i) => {
      const x = i * stepX;
      const y = height - 1 - ((value - min) / range) * (height - 2);
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(' ');

  // Dash length only needs to EXCEED the path length for the draw-in trick;
  // a generous constant keeps this dependency-free and SSR/jsdom-safe.
  const dashLength = (width + height) * 4;

  return (
    <svg
      data-testid="kpi-sparkline"
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      className={className}
      aria-hidden="true"
      focusable="false"
    >
      <polyline
        points={points}
        fill="none"
        stroke={color}
        strokeWidth={1.5}
        strokeLinecap="round"
        strokeLinejoin="round"
        style={{
          strokeDasharray: dashLength,
          strokeDashoffset: drawn ? 0 : dashLength,
          transition: 'stroke-dashoffset 900ms ease-out',
        }}
      />
    </svg>
  );
};

export default Sparkline;
