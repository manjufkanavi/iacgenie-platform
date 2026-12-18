// SPDX-License-Identifier: MPL-2.0
/**
 * Entity index backing the ⌘K command palette — EVOLUTION-PLAN §5 U1.4.
 *
 * Two PURE functions carry the interesting behaviour so they can be unit-tested
 * without a DOM:
 *   buildEntityGroups()  normalises heterogeneous service payloads into groups
 *   searchEntities()     scores/groups/caps them deterministically
 *
 * Ordering is deterministic on purpose: score descending, then the ORIGINAL
 * insertion index ascending. Two identical scores never flip-flop between
 * renders, which keeps keyboard navigation predictable.
 */

import { SETTINGS_TAB_IDS, settingsTabPath, SettingsTabId } from '../settings/settingsTabs';

export type EntityGroupId = 'pages' | 'settings' | 'projects' | 'runs' | 'generations' | 'actions' | 'recents';

export interface EntityItem {
  /** Stable identity, unique inside its group (also the React key). */
  id: string;
  title: string;
  subtitle?: string;
  /** Extra searchable tokens (route, status, model, provider…). */
  keywords?: string[];
  /** Destination for pages/actions/entities with a route. */
  href?: string;
  /** Free-form activation payload for actions. */
  actionId?: string;
}

export interface EntityGroup {
  id: EntityGroupId;
  label: string;
  items: EntityItem[];
}

export interface ScoredEntityItem extends EntityItem {
  score: number;
  /** Index the item had before scoring — the deterministic tie-breaker. */
  order: number;
}

export interface ScoredEntityGroup extends EntityGroup {
  items: ScoredEntityItem[];
}

/** Results ceiling per group (spec: 8). */
export const MAX_RESULTS_PER_GROUP = 8;

export interface ProjectLike {
  id: string;
  name?: string | null;
  description?: string | null;
}

export interface RunLike {
  id: string;
  name?: string | null;
  status?: string | null;
  created_at?: string | null;
}

export interface GenerationLike {
  id: string;
  prompt?: string | null;
  status?: string | null;
  modelId?: string | null;
  provider?: string | null;
  createdAt?: string | null;
}

export interface EntityIndexInput {
  projects?: ProjectLike[] | null;
  runs?: RunLike[] | null;
  generations?: GenerationLike[] | null;
}

/**
 * Static route inventory mirroring App.tsx. Kept here (not imported from the
 * router) so the palette works on any screen and never drags the router graph
 * into a hot path.
 */
export const STATIC_PAGES: EntityItem[] = [
  { id: 'page:dashboard', title: 'Dashboard', subtitle: 'Overview of activity', keywords: ['home'], href: '/dashboard' },
  { id: 'page:generator', title: 'Generate', subtitle: 'Turn a prompt into infrastructure', keywords: ['new', 'prompt'], href: '/generator' },
  { id: 'page:architect', title: 'Architect', subtitle: 'Compare priced designs', keywords: ['design'], href: '/architect' },
  { id: 'page:runs', title: 'Runs', subtitle: 'Every pipeline execution', keywords: ['workflows', 'history'], href: '/pipelines' },
  { id: 'page:deployments', title: 'Deployments', subtitle: 'Applied infrastructure', keywords: ['apply'], href: '/deployments' },
  { id: 'page:analytics', title: 'Usage Analytics', subtitle: 'Cost and usage', keywords: ['spend'], href: '/usage-analytics' },
  { id: 'page:settings', title: 'Settings', subtitle: 'Project, models, Git', keywords: ['configure'], href: '/settings' },
  { id: 'page:model-config', title: 'AI Models', subtitle: 'Connect a provider', keywords: ['llm', 'provider'], href: '/settings/model-config' },
  { id: 'page:developer', title: 'Developer Settings', subtitle: 'Keys and webhooks', keywords: ['api'], href: '/settings/developer' },
  { id: 'page:audit', title: 'Audit Log', subtitle: 'Who did what', keywords: ['compliance'], href: '/settings/audit-log' },
  { id: 'page:review', title: 'Runs awaiting review', subtitle: 'Approval queue', keywords: ['approval'], href: '/pipelines?status=awaiting_human' },
  { id: 'page:drift', title: 'Drift', subtitle: 'What actually differs', keywords: ['drift', 'terraform', 'tofu', 'config'], href: '/drift' },
  { id: 'page:team', title: 'Team Members', subtitle: 'Access and roles', keywords: ['rbac'], href: '/settings/team' },
  { id: 'page:docs', title: 'Documentation', subtitle: 'Guides and glossary', keywords: ['help'], href: '/docs' },
];

/**
 * P2-3 — Settings search index. Every settings tab gets an entry so typing
 * 'webhook' lands on Integrations and 'danger' on the Danger Zone, without
 * the operator ever opening the settings page first. Titles follow the
 * 'Settings: <Tab>' contract; keywords carry the synonyms users actually type.
 */
interface SettingsEntryMeta {
  title: string;
  subtitle: string;
  keywords: string[];
}

// t_ee25c366 — typed as Record<SettingsTabId, …> so a new settings tab WITHOUT
// an entry here is a BUILD ERROR, not an import-time crash in the palette
// (SETTINGS_ENTRIES dereferences meta unconditionally for every tab id).
const SETTINGS_ENTRY_META: Record<SettingsTabId, SettingsEntryMeta> = {
  project: { title: 'Settings: Project Info', subtitle: 'Name, description and ownership', keywords: ['project', 'info', 'name'] },
  'model-config': { title: 'Settings: AI Models', subtitle: 'Connect a provider or endpoint', keywords: ['llm', 'provider', 'model', 'ai', 'openai', 'anthropic'] },
  git: { title: 'Settings: Git', subtitle: 'Repository and sync configuration', keywords: ['git', 'repository', 'repo', 'vcs'] },
  team: { title: 'Settings: Team', subtitle: 'Members, roles and access', keywords: ['team', 'members', 'roles', 'rbac', 'invite'] },
  'cloud-credentials': { title: 'Settings: Cloud Credentials', subtitle: 'AWS, GCP and Azure keys', keywords: ['credentials', 'cloud', 'aws', 'gcp', 'azure', 'keys', 'secrets'] },
  integrations: { title: 'Settings: Integrations', subtitle: 'Webhooks and external services', keywords: ['integrations', 'webhook', 'webhooks', 'slack', 'notifications'] },
  sso: { title: 'Settings: SSO', subtitle: 'Identity provider and group mapping', keywords: ['sso', 'idp', 'saml', 'oidc', 'federation', 'identity'] },
  state: { title: 'Settings: State', subtitle: 'Remote state backends and sealing', keywords: ['state', 'backend', 'terraform', 'openbao', 'kek'] },
  developer: { title: 'Settings: Developer API Keys', subtitle: 'Personal access tokens', keywords: ['developer', 'api', 'key', 'token'] },
  'audit-log': { title: 'Settings: Audit Log', subtitle: 'Who did what, when', keywords: ['audit', 'log', 'compliance', 'history'] },
  license: { title: 'Settings: License', subtitle: 'Plan and billing', keywords: ['license', 'billing', 'plan', 'subscription'] },
  cm: { title: 'Settings: Configuration Management', subtitle: 'Ansible, Chef and friends', keywords: ['cm', 'configuration', 'ansible', 'chef', 'puppet'] },
  // t_ee25c366 — deployment sandbox operations tab.
  sandbox: { title: 'Settings: Deployment Sandbox', subtitle: 'Throwaway deploy, verify and teardown', keywords: ['sandbox', 'deploy', 'verify', 'teardown', 'container', 'docker', 'simulate', 'sim'] },
  advanced: { title: 'Settings: Danger Zone', subtitle: 'Advanced — destructive project actions', keywords: ['danger', 'danger zone', 'advanced', 'destroy', 'delete', 'teardown', 'destructive'] },
};

export const SETTINGS_ENTRIES: EntityItem[] = SETTINGS_TAB_IDS.map((tab) => {
  const meta = SETTINGS_ENTRY_META[tab];
  return {
    id: `settings:${tab}`,
    title: meta.title,
    subtitle: meta.subtitle,
    keywords: ['settings', ...meta.keywords],
    href: settingsTabPath(tab),
  };
});

const GROUP_LABELS: Record<EntityGroupId, string> = {
  pages: 'Pages',
  settings: 'Settings',
  projects: 'Projects',
  runs: 'Runs',
  generations: 'Generations',
  actions: 'Actions',
  recents: 'Recently opened',
};

const asArray = <T,>(value?: T[] | null): T[] => (Array.isArray(value) ? value : []);

const trim = (value: unknown, fallback: string): string => {
  const text = typeof value === 'string' ? value.trim() : '';
  return text || fallback;
};

/** Normalises raw service rows into ordered, capped groups. Pure. */
export function buildEntityGroups(input: EntityIndexInput): EntityGroup[] {
  const projects = asArray(input?.projects).map<ProjectLike>((project, index) => ({
    id: trim(project?.id, `project-${index}`),
    name: project?.name,
    description: project?.description,
  }));

  const runs = asArray(input?.runs).map<RunLike>((run, index) => ({
    id: trim(run?.id, `run-${index}`),
    name: run?.name,
    status: run?.status,
    created_at: run?.created_at,
  }));

  const generations = asArray(input?.generations).map<GenerationLike>((generation, index) => ({
    id: trim(generation?.id, `generation-${index}`),
    prompt: generation?.prompt,
    status: generation?.status,
    modelId: generation?.modelId,
    provider: generation?.provider,
    createdAt: generation?.createdAt,
  }));

  const groups: EntityGroup[] = [
    { id: 'pages', label: GROUP_LABELS.pages, items: STATIC_PAGES.slice() },
    // P2-3 — every settings tab is addressable from the palette.
    { id: 'settings', label: GROUP_LABELS.settings, items: SETTINGS_ENTRIES.slice() },
    {
      id: 'projects',
      label: GROUP_LABELS.projects,
      items: projects.map((project) => ({
        id: `project:${project.id}`,
        title: trim(project.name, 'Untitled project'),
        subtitle: trim(project.description, 'Project'),
        keywords: ['project', project.id],
        // Project entities land on the Project Info tab (U1.6 deep links).
        href: '/settings/project',
      })),
    },
    {
      id: 'runs',
      label: GROUP_LABELS.runs,
      items: runs.map((run) => ({
        id: `run:${run.id}`,
        title: trim(run.name, `Run ${run.id}`),
        subtitle: trim(run.status, 'Run'),
        keywords: ['run', run.status || '', run.created_at || ''],
        href: `/pipelines/${encodeURIComponent(run.id)}`,
      })),
    },
    {
      id: 'generations',
      label: GROUP_LABELS.generations,
      items: generations.map((generation) => ({
        id: `generation:${generation.id}`,
        title: trim(generation.prompt, `Generation ${generation.id}`),
        subtitle: trim(generation.modelId || generation.provider, 'Generation'),
        keywords: ['generation', generation.status || '', generation.provider || '', generation.modelId || ''],
        href: `/pipelines/${encodeURIComponent(generation.id)}`,
      })),
    },
  ];

  // The settings registry intentionally outranks the generic cap: every tab
  // stays discoverable ('danger' must never lose to eight other rows).
  const capFor = (group: EntityGroup): number =>
    group.id === 'settings' ? Math.max(MAX_RESULTS_PER_GROUP, SETTINGS_ENTRIES.length) : MAX_RESULTS_PER_GROUP;

  return groups.map((group) => ({ ...group, items: group.items.slice(0, capFor(group)) }));
}

const tokenize = (value: string): string[] =>
  value
    .toLowerCase()
    .split(/[^a-z0-9]+/i)
    .filter(Boolean);

/** Scores one item against a lower-cased query. Higher is better. */
export function scoreEntityItem(item: EntityItem, query: string): number {
  const needle = query.trim().toLowerCase();
  if (!needle) return 0;

  const title = item.title.toLowerCase();
  const haystackParts = [item.subtitle || '', ...(item.keywords || [])].join(' ').toLowerCase();

  let best = 0;
  if (title === needle) best = Math.max(best, 120);
  if (title.startsWith(needle)) best = Math.max(best, 100 - Math.min(title.indexOf(needle), 20));
  if (tokenize(title).some((word) => word.startsWith(needle))) best = Math.max(best, 80);

  const titleIdx = title.indexOf(needle);
  if (titleIdx > 0) best = Math.max(best, 60 - Math.min(titleIdx, 20));

  if (haystackParts.includes(needle)) best = Math.max(best, 30);

  // P2-3 — light fuzzy fallback: the needle's characters appear IN ORDER inside
  // the title (e.g. 'dangrzone' still finds 'Danger Zone'). Only kicks in for
  // queries of 3+ chars so short noise doesn't flood the results.
  if (best === 0 && needle.length >= 3 && isSubsequence(needle, title.replace(/[\s:_-]+/g, ''))) {
    best = 20;
  }

  return best;
}

/** True when every character of `needle` appears in `haystack`, in order. */
function isSubsequence(needle: string, haystack: string): boolean {
  let cursor = 0;
  for (const char of haystack) {
    if (char === needle[cursor]) cursor += 1;
    if (cursor === needle.length) return true;
  }
  return false;
}

/**
 * Filters + ranks every group. Groups that lose all their items disappear so
 * the palette never renders hollow headers.
 */
export function searchEntities(groups: EntityGroup[], query: string): ScoredEntityGroup[] {
  const trimmed = (query || '').trim();

  return groups
    .map((group) => {
      const scored: ScoredEntityItem[] = group.items
        .map((item, order) => ({ ...item, order, score: scoreEntityItem(item, trimmed) }))
        .filter((item) => (trimmed ? item.score > 0 : true))
        .sort((a, b) => (b.score - a.score) || (a.order - b.order))
        .slice(0, MAX_RESULTS_PER_GROUP);

      return { ...group, items: scored };
    })
    .filter((group) => group.items.length > 0);
}

/** Flattens scored groups into a single keyboard-navigation sequence. */
export function flattenScoredGroups(groups: ScoredEntityGroup[]): ScoredEntityItem[] {
  return groups.flatMap((group) => group.items);
}

export { GROUP_LABELS as ENTITY_GROUP_LABELS };
