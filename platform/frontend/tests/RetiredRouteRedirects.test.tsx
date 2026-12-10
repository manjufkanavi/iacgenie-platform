// SPDX-License-Identifier: MPL-2.0
import { describe, expect, it } from 'vitest';
import { Fragment, isValidElement, type ReactElement, type ReactNode } from 'react';
import { render, screen } from '@testing-library/react';
import { MemoryRouter, Navigate, Route, Routes, useLocation } from 'react-router-dom';
import RetiredRouteRedirects, { RETIRED_ROUTE_REDIRECTS } from '../routes/RetiredRouteRedirects';

// ---------------------------------------------------------------------------
// GT-3 — retired-route redirects. The redirect list is DATA, so the behavioural suite is
// driven off the exported table: appending a retirement row extends coverage for free.
// Destinations stand in for the real routes App.tsx registers (/generator, /pipelines).
// ---------------------------------------------------------------------------

/** Reports the router's current pathname so we can prove WHERE the visitor landed. */
const PathProbe = () => {
  const location = useLocation();
  return <span data-testid="probe-pathname">{location.pathname}</span>;
};

const SENTINELS: Record<string, string> = {
  '/generator': 'Sentinel-generator',
  '/pipelines': 'Sentinel-pipelines',
};

const renderAt = (initialPath: string) =>
  render(
    <MemoryRouter initialEntries={[initialPath]}>
      <Routes>
        {/* Same mount shape App.tsx uses: the table expands to a Fragment of <Route>s. */}
        {RetiredRouteRedirects()}
        <Route path="/generator" element={<div>{SENTINELS['/generator']}</div>} />
        <Route path="/pipelines" element={<div>{SENTINELS['/pipelines']}</div>} />
      </Routes>
      <PathProbe />
    </MemoryRouter>
  );

describe('RetiredRouteRedirects — 301-style redirects for retired routes', () => {
  RETIRED_ROUTE_REDIRECTS.forEach(({ from, to }) => {
    it(`redirects ${from} -> ${to}`, () => {
      renderAt(from);

      // The destination screen rendered …
      expect(screen.getByText(SENTINELS[to])).toBeInTheDocument();
      // … and the router is genuinely parked on the destination path.
      expect(screen.getByTestId('probe-pathname').textContent).toBe(to);
    });
  });

  it('covers the five historical deletions plus the GT-3 retirement', () => {
    const fromPaths = RETIRED_ROUTE_REDIRECTS.map((entry) => entry.from);
    expect(fromPaths).toEqual([
      '/generation-history',
      '/generation-diff',
      '/state-timeline',
      '/observability',
      '/admin',
      '/tofu-workbench',
    ]);
    // No duplicate sources — a repeated `from` would make matching order-dependent.
    expect(new Set(fromPaths).size).toBe(fromPaths.length);
    RETIRED_ROUTE_REDIRECTS.filter((entry) => entry.from !== '/tofu-workbench').forEach((entry) => {
      expect(entry.to).toBe('/pipelines');
    });
  });

  it('registers exactly one /tofu-workbench entry and aims it at /generator', () => {
    const matches = RETIRED_ROUTE_REDIRECTS.filter((entry) => entry.from === '/tofu-workbench');
    expect(matches).toHaveLength(1);
    expect(matches[0].to).toBe('/generator');
  });

  it('lands the retired OpenTofu harness on /generator with replace semantics', () => {
    renderAt('/tofu-workbench');

    expect(screen.getByText(SENTINELS['/generator'])).toBeInTheDocument();
    expect(screen.getByTestId('probe-pathname').textContent).toBe('/generator');

    // NOTE ON HISTORY: the entry element is <Navigate to="/generator" replace />, so the
    // redirect REPLACES the retired URL in the stack instead of stacking on top of it —
    // no history entry is created for /tofu-workbench, and Back leaves the app rather than
    // bouncing into the dead link. MemoryRouter keeps a private in-memory stack and does
    // not expose window.history, so the flag cannot be measured through browser APIs here;
    // it is asserted structurally by the next test instead.
  });

  it('emits exactly one <Route path element={<Navigate to replace />} /> per entry', () => {
    const tree = RetiredRouteRedirects();

    // Fragment (never a wrapper component) — react-router >= 6 only hoists
    // <Route>/<Fragment> children out of <Routes>.
    expect(tree.type).toBe(Fragment);

    const children = (tree.props as { children: readonly ReactNode[] }).children;
    expect(children).toHaveLength(RETIRED_ROUTE_REDIRECTS.length);

    children.forEach((child, index) => {
      expect(isValidElement(child)).toBe(true);
      const route = child as ReactElement<{ path: string; element: ReactElement }>;
      const { from, to } = RETIRED_ROUTE_REDIRECTS[index];

      expect(route.type).toBe(Route);
      expect(String(route.key)).toContain(from);
      expect(route.props.path).toBe(from);
      expect(route.props.element.type).toBe(Navigate);
      expect((route.props.element.props as { to: string; replace?: boolean }).to).toBe(to);
      expect((route.props.element.props as { replace?: boolean }).replace).toBe(true);
    });
  });

  it('leaves live routes alone (negative control)', () => {
    renderAt('/generator');

    expect(screen.getByText(SENTINELS['/generator'])).toBeInTheDocument();
    expect(screen.getByTestId('probe-pathname').textContent).toBe('/generator');
  });
});
