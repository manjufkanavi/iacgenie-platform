// SPDX-License-Identifier: MPL-2.0
/**
 * Navigation LABELS (copy) — EVOLUTION-PLAN §5 U1.3 + P2.1 nav consolidation.
 *
 * Labels live here so the vocabulary sweep ("Workflows" -> "Runs", no
 * "Workspace" synonyms) has exactly one place to edit and one place for tests
 * to assert against. ROUTES and view identifiers are untouched on purpose:
 * `/pipelines`, `pipeline-dashboard` and friends stay byte-identical so deep
 * links, bookmarks and analytics keep working.
 *
 * P2.1 collapsed the sidebar to six destinations; the retired surfaces
 * (Session Manager / Human Review / Usage Analytics / Docs / API Reference /
 * Billing / Developer / Audit Log / Licensing / Team Members) live on as
 * redirects and Settings tabs, never as top-level nav labels.
 */

/** The six canonical nav labels — one flat list, no sections. */
export const NAV_ITEM_LABELS = {
  dashboard: 'Dashboard',
  generator: 'Generate',   // was the hardcoded "Generator" in Sidebar
  runs: 'Runs',
  deployments: 'Deployments',
  drift: 'Drift',          // naming decision: never "Drift Inbox"
  proposals: 'Proposals',  // guarded remediation inbox (kanban t_85105564)
  settings: 'Settings',    // never "Project Settings" again
} as const;

/** Screen-reader label for the desktop nav landmark (was "Workspace navigation"). */
export const SIDEBAR_ARIA_LABEL = 'Primary navigation';

export const MOBILE_NAV_ARIA_LABEL = 'Mobile navigation';

/**
 * Bottom-bar destinations (EVOLUTION-PLAN §5 U1.13, P2.1 slot swap).
 *
 * The phone nav mirrors the six-item IA: Dashboard, Generate, Runs, Drift,
 * Settings (Deployments never had a mobile slot). Labels are pulled from the
 * SAME constants the sidebar uses, so a rename happens once. Icons + labels +
 * active state stay in sync with `layout/MobileNav.tsx`.
 */
export const MOBILE_NAV_ITEM_LABELS = {
  dashboard: NAV_ITEM_LABELS.dashboard,
  generator: NAV_ITEM_LABELS.generator,
  runs: NAV_ITEM_LABELS.runs,
  drift: NAV_ITEM_LABELS.drift,
  proposals: NAV_ITEM_LABELS.proposals,
  settings: NAV_ITEM_LABELS.settings,
} as const;

export type MobileNavItemId = keyof typeof MOBILE_NAV_ITEM_LABELS;

/** Smallest comfortable thumb target (WCAG 2.5.5 / Apple HIG floor). */
export const MIN_TOUCH_TARGET_CLASS = 'min-h-[44px] min-w-[44px] sm:min-h-0 sm:min-w-0';
