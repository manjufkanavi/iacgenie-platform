// SPDX-License-Identifier: MPL-2.0
/**
 * 301-style redirects for retired / deleted routes.
 *
 * Screens get consolidated, renamed or superseded, but the old URLs live on forever in
 * bookmarks, chat threads, support tickets and search engines. Instead of letting such a
 * deep link fall through to the catch-all route — which silently renders an unrelated
 * screen — every retired path answers with a permanent-feeling client-side redirect to
 * the closest living destination.
 *
 * Contract: each entry contributes EXACTLY one
 *
 *   <Route path={from} element={<Navigate to={to} replace />} />
 *
 * `replace` matters: the retired URL is swapped OUT of the history stack instead of being
 * stacked on top of it, so Back leaves the app rather than bouncing into the dead link.
 * Entries flagged `carryQuery` render `QueryCarryingRedirect` instead — same replace
 * semantics, but the incoming query string is preserved across the hop.
 *
 * History: these rows used to be hand-written inline in `App.tsx` under the
 * "301 redirects for deleted routes" heading. GT-3 lifted them into data so the retirement
 * list is one readable, unit-tested place instead of scattered markup, and so retiring
 * another route is a one-line data change.
 *
 * MOUNTING NOTE (verified against react-router 7): route elements only count where the
 * router collects them. `<Routes>` accepts exclusively `<Route>` / `<React.Fragment>`
 * children — a wrapper *component* trips the invariant "[...] is not a <Route> component"
 * — while a `<Route>` rendered on its own trips "A <Route> is only ever to be used as the
 * child of <Routes> element, never rendered directly". `RetiredRouteRedirects` therefore
 * returns a Fragment ELEMENT assembled from the table, and `App.tsx` mounts it as
 * `{RetiredRouteRedirects()}`: the call hands `<Routes>` a Fragment whose children are the
 * `<Route>` pairs, which the router hoists into the route tree. Dropping
 * `<RetiredRouteRedirects />` in its place would render those `<Route>` elements directly
 * and throw at runtime.
 */
import { Fragment, type FC, type ReactElement } from 'react';
import { Navigate, Route, useLocation } from 'react-router-dom';

/** Retired request path -> surviving destination. Order is irrelevant (exact-match routing). */
export const RETIRED_ROUTE_REDIRECTS: ReadonlyArray<{ from: string; to: string; carryQuery?: boolean }> = [
  { from: '/generation-history', to: '/pipelines' },
  { from: '/generation-diff', to: '/pipelines' },
  { from: '/state-timeline', to: '/pipelines' },
  { from: '/observability', to: '/pipelines' },
  { from: '/admin', to: '/pipelines' },
  // GT-3 — the OpenTofu QA harness is retired: the Generator's Monaco workspace is the
  // single surface for fmt/init/validate/plan/apply. Per
  // GENERATOR_TOFU_FLOW_SPEC.md section 5 ("Retiring /tofu-workbench") the page component
  // is deleted and the URL survives only as this redirect.
  { from: '/tofu-workbench', to: '/generator' },
  // P2.1 — nav consolidation: Human Review folds into the Runs board's
  // "Needs you" bucket; account surfaces move under /settings tabs.
  { from: '/human-review', to: '/pipelines?status=awaiting_human' },
  { from: '/billing', to: '/settings/billing' },
  { from: '/developer', to: '/settings/developer' },
  { from: '/audit-log', to: '/settings/audit-log' },
  { from: '/team-members', to: '/settings/team' },
  { from: '/license', to: '/settings/license' },
  // The clarify-agent wizard page was redundant with the Generator; new runs
  // start at /generator like every other entry point.
  { from: '/pipelines/new', to: '/generator' },
  // T4 — the public API Reference (SwaggerPage) is removed entirely; the
  // customer docs at /docs are the closest living destination.
  { from: '/api-docs', to: '/docs' },
  // T8 — drift lane consolidation: the F2.8 inbox and the T4 proposals inbox fold into the
  // single Drift Workspace. Query strings (?event=, ?proposal=) ride along so bell deep
  // links and bookmarks keep their target.
  { from: '/drift-inbox', to: '/drift', carryQuery: true },
  { from: '/proposals-inbox', to: '/drift', carryQuery: true },
];

/**
 * Redirect that carries the incoming query string across — `/drift-inbox?event=X` must
 * land on `/drift?event=X`, not the bare page. Same `replace` semantics as the plain
 * rows: the retired URL leaves the history stack.
 */
export const QueryCarryingRedirect: FC<{ to: string }> = ({ to }) => {
  const { search } = useLocation();
  return <Navigate to={`${to}${search}`} replace />;
};

/** Maps the table to one keyed `<Route>`/`<Navigate replace />` pair per retired path. */
const RetiredRouteRedirects = (): ReactElement => (
  <Fragment>
    {RETIRED_ROUTE_REDIRECTS.map(({ from, to, carryQuery }) => (
      <Route
        key={from}
        path={from}
        element={carryQuery ? <QueryCarryingRedirect to={to} /> : <Navigate to={to} replace />}
      />
    ))}
  </Fragment>
);

export default RetiredRouteRedirects;
