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
} as const;

/** Screen-reader label for the desktop nav landmark (was "Workspace navigation"). */
export const SIDEBAR_ARIA_LABEL = 'Primary navigation';

export const MOBILE_NAV_ARIA_LABEL = 'Mobile navigation';
