// SPDX-License-Identifier: MPL-2.0
/**
 * Navigation LABELS (copy) — EVOLUTION-PLAN §5 U1.3.
 *
 * Labels live here so the vocabulary sweep ("Workflows" -> "Runs", no
 * "Workspace" synonyms) has exactly one place to edit and one place for tests
 * to assert against. ROUTES and view identifiers are untouched on purpose:
 * `/pipelines`, `pipeline-dashboard` and friends stay byte-identical so deep
 * links, bookmarks and analytics keep working.
 */

export type SidebarSectionId = 'workspace' | 'pipelines' | 'manage' | 'resources';

/** Collapsible sidebar group headings, keyed by the Sidebar's internal section ids. */
export const SIDEBAR_SECTION_LABELS: Record<SidebarSectionId, string> = {
  // Was "Workspace" — killed as a synonym of the canonical "Project" noun.
  workspace: 'Build',
  // Was "Workflows".
  pipelines: 'Runs',
  manage: 'Manage',
  resources: 'Resources',
};

/** Destinations whose user-facing label changed in the U1.3 sweep. */
export const NAV_ITEM_LABELS = {
  runs: 'Runs',
  sessions: 'Session Manager',
  architect: 'Architect',
  /** F2.8 — the drift inbox (EVOLUTION-PLAN §F2.5-F2.8). */
  driftInbox: 'Drift Inbox',
  /** F8.6 — the people room; matches the page's own <h1>. */
  teamMembers: 'Team Members',
  /** P5.6 — the recipe gallery; matches the page's own <h1>. */
  recipes: 'Recipe Gallery',
} as const;

/** Screen-reader label for the desktop nav landmark (was "Workspace navigation"). */
export const SIDEBAR_ARIA_LABEL = 'Primary navigation';

export const MOBILE_NAV_ARIA_LABEL = 'Mobile navigation';

/**
 * Bottom-bar destinations (EVOLUTION-PLAN §5 U1.13).
 *
 * The phone nav used to say "Analytics" and "Settings" while the desktop rail
 * said "Usage Analytics" and "Project Settings" — two vocabularies for the same
 * two rooms. These labels are pulled from the SAME constants the sidebar uses,
 * so a rename happens once. Icons + labels + active state stay in sync with
 * `layout/MobileNav.tsx`.
 */
export const MOBILE_NAV_ITEM_LABELS = {
  dashboard: 'Dashboard',
  generator: 'Generator',
  runs: NAV_ITEM_LABELS.runs,
  analytics: 'Usage Analytics',
  settings: 'Project Settings',
} as const;

export type MobileNavItemId = keyof typeof MOBILE_NAV_ITEM_LABELS;

/** Smallest comfortable thumb target (WCAG 2.5.5 / Apple HIG floor). */
export const MIN_TOUCH_TARGET_CLASS = 'min-h-[44px] min-w-[44px] sm:min-h-0 sm:min-w-0';
