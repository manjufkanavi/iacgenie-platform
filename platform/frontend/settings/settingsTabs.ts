// SPDX-License-Identifier: MPL-2.0
/**
 * Settings tab registry — EVOLUTION-PLAN §5 U1.6.
 *
 * One ordered list drives (a) the tab bar, (b) the `/settings/<tab>` deep link
 * and (c) the "unknown tab falls back to the first tab" redirect. Order matters:
 * the FIRST entry is the landing tab and the LAST one is "Advanced" (the home
 * of the destructive project actions moved there by U1.5).
 */

export const SETTINGS_TAB_IDS = [
  'project',
  'model-config',
  'git',
  'team',
  'cloud-credentials',
  'integrations',
  // F8.7 - IdP group -> role mapping (SSO). Sits beside 'integrations': it is
  // federation configuration, not project configuration. Contract kept:
  // 'advanced' stays LAST.
  'sso',
  // F2.2 - remote state + OpenBao KEKs (where state lives, how it is sealed).
  'state',
  // P2.1 - account-level surfaces folded in from the retired sidebar:
  // developer API keys, audit log, licensing. New tab ids go ABOVE
  // 'cm'/'advanced' per the placement contract ('advanced' stays LAST).
  'developer',
  'audit-log',
  'license',
  // F1.5 - configuration management. Contract: 'advanced' stays LAST (it is the
  // home of the destructive project actions), so every new tab goes ABOVE it.
  'cm',
  // t_ee25c366 - deployment sandbox operations (gated on cm_sim_enabled).
  'sandbox',
  'advanced',
] as const;

export type SettingsTabId = (typeof SETTINGS_TAB_IDS)[number];

/** Landing tab whenever the URL carries nothing usable. */
export const DEFAULT_SETTINGS_TAB: SettingsTabId = SETTINGS_TAB_IDS[0];

export function isKnownSettingsTab(value: unknown): value is SettingsTabId {
  return typeof value === 'string' && (SETTINGS_TAB_IDS as readonly string[]).includes(value);
}

/** Deep link for a tab. Always rooted so it survives nested mounts. */
export function settingsTabPath(tab: SettingsTabId | string): string {
  return `/settings/${isKnownSettingsTab(tab) ? tab : DEFAULT_SETTINGS_TAB}`;
}

/**
 * UX overhaul — grouped navigation IA. The flat SETTINGS_TAB_IDS contract is
 * untouched (order, membership, 'advanced' stays LAST); this is an ADDITIVE
 * presentation grouping used by the desktop sidebar only. Every tab id appears
 * exactly once and the union of all groups equals SETTINGS_TAB_IDS.
 */
export interface SettingsTabGroup {
  id: string;
  label: string;
  tabs: readonly SettingsTabId[];
}

export const SETTINGS_GROUPS: readonly SettingsTabGroup[] = [
  { id: 'project', label: 'Project', tabs: ['project', 'git', 'team'] },
  { id: 'ai', label: 'AI & Agents', tabs: ['model-config'] },
  { id: 'integrations', label: 'Integrations & Federation', tabs: ['cloud-credentials', 'integrations', 'sso'] },
  { id: 'ops', label: 'State & Ops', tabs: ['state', 'cm', 'sandbox'] },
  { id: 'account', label: 'Account', tabs: ['developer', 'audit-log', 'license'] },
  { id: 'advanced', label: 'Advanced', tabs: ['advanced'] },
];
