// SPDX-License-Identifier: MPL-2.0
import { describe, expect, it } from 'vitest';
import { Fragment, isValidElement, type ReactElement, type ReactNode } from 'react';
import { render, screen } from '@testing-library/react';
import { MemoryRouter, Navigate, Route, Routes, useLocation } from 'react-router-dom';
import RetiredRouteRedirects, { RETIRED_ROUTE_REDIRECTS, QueryCarryingRedirect } from '../routes/RetiredRouteRedirects';

// ---------------------------------------------------------------------------
// GT-3 — retired-route redirects. The redirect list is DATA, so the behavioural suite is
// driven off the exported table: appending a retirement row extends coverage for free.
// Destinations stand in for the real routes App.tsx registers (/generator, /pipelines).
// ---------------------------------------------------------------------------

/**
 * Reports the router's current pathname AND search so we can prove WHERE the
 * visitor landed — including query-carrying destinations like
 * `/pipelines?status=awaiting_human`, which a pathname-only probe cannot see.
 */
const PathProbe = () => {
  const location = useLocation();
  return <span data-testid="probe-pathname">{`${location.pathname}${location.search}`}</span>;
};

/**
 * P2.1 harness rework: each entry registers ONLY its own destination, with a
 * sentinel keyed by the FULL `to` (pathname + search). Each render is a fresh
 * router, so `/pipelines` and `/pipelines?status=awaiting_human` never collide.
 */
const renderAt = (from: string, to: string) =>
  render(
    <MemoryRouter initialEntries={[from]}>
      <Routes>
        {/* Same mount shape App.tsx uses: the table expands to a Fragment of <Route>s. */}
        {RetiredRouteRedirects()}
        <Route path={to.split('?')[0]} element={<div>{`Sentinel:${to}`}</div>} />
      </Routes>
      <PathProbe />
    </MemoryRouter>
  );

describe('RetiredRouteRedirects — 301-style redirects for retired routes', () => {
  RETIRED_ROUTE_REDIRECTS.forEach(({ from, to }) => {
    it(`redirects ${from} -> ${to}`, () => {
      renderAt(from, to);

      // The destination screen rendered …
      expect(screen.getByText(`Sentinel:${to}`)).toBeInTheDocument();
      // … and the router is genuinely parked on the destination (path + search).
      expect(screen.getByTestId('probe-pathname').textContent).toBe(to);
    });
  });

  it('covers the five historical deletions, GT-3, the P2.1 consolidations, the T4 API Reference retirement and the T8 drift consolidation', () => {
    const fromPaths = RETIRED_ROUTE_REDIRECTS.map((entry) => entry.from);
    expect(fromPaths).toEqual([
      '/generation-history',
      '/generation-diff',
      '/state-timeline',
      '/observability',
      '/admin',
      '/tofu-workbench',
      // P2.1 — nav consolidation rows, in append order.
      '/human-review',
      '/billing',
      '/developer',
      '/audit-log',
      '/team-members',
      '/license',
      '/pipelines/new',
      // T4 — the public API Reference surface was removed entirely; /api-docs
      // redirects to the customer docs.
      '/api-docs',
      // T8 — the two drift-lane inboxes fold into the unified workspace. Their
      // retirement rows keep append order last.
      '/drift-inbox',
      '/proposals-inbox',
    ]);
    // No duplicate sources — a repeated `from` would make matching order-dependent.
    expect(new Set(fromPaths).size).toBe(fromPaths.length);
    // Explicit spot checks replace the old "everything goes to /pipelines" rule:
    // destinations now span the Runs board (with a seeded query) and Settings tabs.
    const byFrom = Object.fromEntries(RETIRED_ROUTE_REDIRECTS.map((e) => [e.from, e.to]));
    expect(byFrom['/human-review']).toBe('/pipelines?status=awaiting_human');
    expect(byFrom['/billing']).toBe('/settings/billing');
    expect(byFrom['/team-members']).toBe('/settings/team');
    expect(byFrom['/drift-inbox']).toBe('/drift');
    expect(byFrom['/proposals-inbox']).toBe('/drift');
  });

  it('registers exactly one /tofu-workbench entry and aims it at /generator', () => {
    const matches = RETIRED_ROUTE_REDIRECTS.filter((entry) => entry.from === '/tofu-workbench');
    expect(matches).toHaveLength(1);
    expect(matches[0].to).toBe('/generator');
  });

  it('lands the retired OpenTofu harness on /generator with replace semantics', () => {
    renderAt('/tofu-workbench', '/generator');

    expect(screen.getByText('Sentinel:/generator')).toBeInTheDocument();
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
      const entry = RETIRED_ROUTE_REDIRECTS[index];
      if (entry.carryQuery) {
        expect(route.props.element.type).toBe(QueryCarryingRedirect);
        expect((route.props.element.props as { to: string }).to).toBe(to);
      } else {
        expect(route.props.element.type).toBe(Navigate);
        expect((route.props.element.props as { to: string; replace?: boolean }).to).toBe(to);
        expect((route.props.element.props as { replace?: boolean }).replace).toBe(true);
      }
    });
  });

  it('leaves live routes alone (negative control)', () => {
    renderAt('/generator', '/generator');

    expect(screen.getByText('Sentinel:/generator')).toBeInTheDocument();
    expect(screen.getByTestId('probe-pathname').textContent).toBe('/generator');
  });

  it('carries the query string across a carryQuery redirect (T8)', () => {
    renderAt('/drift-inbox?event=evt-9', '/drift');
    expect(screen.getByTestId('probe-pathname').textContent).toBe('/drift?event=evt-9');
    expect(screen.getByText('Sentinel:/drift')).toBeInTheDocument();
  });

  it('carries ?proposal= across the proposals-inbox retirement (T8)', () => {
    renderAt('/proposals-inbox?proposal=prop-7', '/drift');
    expect(screen.getByTestId('probe-pathname').textContent).toBe('/drift?proposal=prop-7');
  });
});
