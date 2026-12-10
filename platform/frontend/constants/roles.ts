// SPDX-License-Identifier: MPL-2.0
/**
 * THE role vocabulary (EVOLUTION-PLAN §5 U1.11).
 *
 * Before this module the app invented a role name per screen: the Team page
 * offered Owner/Admin/Editor/Viewer, the invite form repeated it, member cards
 * capitalised whatever the backend sent back and permission copy talked about
 * "owners or administrators". Four screens, four vocabularies, nobody agreeing
 * on what a person is allowed to do.
 *
 * ONE matrix, FOUR roles, each with a plain-language blurb:
 *   owner  – Full control incl. billing and deletion
 *   admin  – Manage people, settings and deployments
 *   member – Create and run infrastructure
 *   viewer – Read-only access
 *
 * Backend enums drift (`Administrator`, `super user`, `EDITOR`, ...). They are
 * translated ONCE, at the boundary, by `normalizeRole`; nothing downstream ever
 * sees a foreign spelling. Unknown values degrade to `member` and shout in the
 * console — a wrong-but-labelled role beats a crash or a silent privilege leak.
 *
 * SCOPE RULE: copy only. Wire payloads keep sending lowercase canonical values.
 */

/** Canonical roles, ordered most-privileged first. */
export const ROLE_VALUES = ['owner', 'admin', 'member', 'viewer'] as const;

export type Role = (typeof ROLE_VALUES)[number];

export interface RoleDefinition {
  /** Value sent to / received from the API. Always lowercase canonical. */
  value: Role;
  /** The ONLY user-facing name for this role. */
  label: string;
  /** Plain-language explanation of what the role can do. */
  blurb: string;
}

export const ROLES: readonly RoleDefinition[] = [
  {
    value: 'owner',
    label: 'Owner',
    blurb: 'Full control incl. billing and deletion.',
  },
  {
    value: 'admin',
    label: 'Admin',
    blurb: 'Manage people, settings and deployments.',
  },
  {
    value: 'member',
    label: 'Member',
    blurb: 'Create and run infrastructure.',
  },
  {
    value: 'viewer',
    label: 'Viewer',
    blurb: 'Read-only access.',
  },
] as const;

export const ROLE_BY_VALUE: Record<Role, RoleDefinition> = ROLES.reduce(
  (acc, role) => {
    acc[role.value] = role;
    return acc;
  },
  {} as Record<Role, RoleDefinition>,
);

export const ROLE_LABELS: Record<Role, string> = ROLES.reduce(
  (acc, role) => {
    acc[role.value] = role.label;
    return acc;
  },
  {} as Record<Role, string>,
);

export const ROLE_BLURBS: Record<Role, string> = ROLES.reduce(
  (acc, role) => {
    acc[role.value] = role.blurb;
    return acc;
  },
  {} as Record<Role, string>,
);

/** Hover/focus copy for a role chip or selector — one string per role, forever. */
export const ROLE_TOOLTIPS: Record<Role, string> = ROLE_BLURBS;

/** Copy shown on a visible-but-disabled control the caller may not operate. */
export const PERMISSION_HINTS = {
  manageTeam: 'Requires admin role.',
  manageBilling: 'Requires owner role.',
  deleteProject: 'Requires owner role.',
  deploy: 'Requires member role.',
} as const;

export type PermissionGate = keyof typeof PERMISSION_HINTS;

/**
 * Legacy spellings -> canonical role. Case-insensitive, punctuation-tolerant
 * (`super-user`, `SUPER USER`, `Site Admin` all land where they belong).
 */
const LEGACY_ROLE_ALIASES: Record<string, Role> = {
  // owner family
  owner: 'owner',
  superadmin: 'owner',
  siteadmin: 'owner',
  // admin family
  admin: 'admin',
  administrator: 'admin',
  sysadmin: 'admin',
  superuser: 'admin',
  super: 'admin',
  // member family (everything that may WRITE)
  member: 'member',
  editor: 'member',
  writer: 'member',
  contributor: 'member',
  developer: 'member',
  standard: 'member',
  // viewer family (everything that only READS)
  viewer: 'viewer',
  reader: 'viewer',
  readonly: 'viewer',
  guest: 'viewer',
  observer: 'viewer',
};

const FALLBACK_ROLE: Role = 'member';

const squashed = (raw: string): string => raw.trim().toLowerCase().replace(/[\s_\-.]+/g, '');

/**
 * Translate ANY incoming role spelling into a canonical {@link Role}.
 *
 * Unknown/blank input NEVER throws: it falls back to the least privileged
 * writable role (`member`) and warns once per call so the drift is visible in
 * development instead of silently granting surprise powers.
 */
export function normalizeRole(raw: unknown): Role {
  if (typeof raw !== 'string') {
    console.warn(`[roles] Unrecognised role value ${String(raw)} — falling back to "${FALLBACK_ROLE}".`);
    return FALLBACK_ROLE;
  }

  const key = squashed(raw);
  if (!key) {
    console.warn('[roles] Empty role value — falling back to "member".');
    return FALLBACK_ROLE;
  }

  const canonical = LEGACY_ROLE_ALIASES[key];
  if (canonical) return canonical;

  console.warn(`[roles] Unknown role "${raw}" — falling back to "member".`);
  return FALLBACK_ROLE;
}

/** Display label for any raw role value (normalises first). */
export function roleLabel(raw: unknown): string {
  return ROLE_LABELS[normalizeRole(raw)];
}

/** Plain-language capability blurb for any raw role value. */
export function roleBlurb(raw: unknown): string {
  return ROLE_BLURBS[normalizeRole(raw)];
}

/** Alias kept for call sites that talk about tooltips explicitly. */
export const roleTooltip = roleBlurb;

/** True when the role may invite/remove people and change project settings. */
export function canManageTeam(raw: unknown): boolean {
  const role = normalizeRole(raw);
  return role === 'owner' || role === 'admin';
}

/** True when the role may pay bills and destroy the project. */
export function canOwnProject(raw: unknown): boolean {
  return normalizeRole(raw) === 'owner';
}

/** True when the role may create and run infrastructure. */
export function canDeploy(raw: unknown): boolean {
  const role = normalizeRole(raw);
  return role === 'owner' || role === 'admin' || role === 'member';
}

/**
 * Hint for a control the user can SEE but not USE. Returns null when the user
 * is allowed, so callers can hide genuinely-secret affordances and only annotate
 * the visible-but-disabled ones (never a silent disappearance).
 */
export function permissionHint(gate: PermissionGate, raw: unknown): string | null {
  const role = normalizeRole(raw);
  switch (gate) {
    case 'manageTeam':
      return canManageTeam(role) ? null : PERMISSION_HINTS.manageTeam;
    case 'manageBilling':
    case 'deleteProject':
      return canOwnProject(role) ? null : gate === 'manageBilling' ? PERMISSION_HINTS.manageBilling : PERMISSION_HINTS.deleteProject;
    case 'deploy':
      return canDeploy(role) ? null : PERMISSION_HINTS.deploy;
    default:
      return null;
  }
}

export default ROLES;
