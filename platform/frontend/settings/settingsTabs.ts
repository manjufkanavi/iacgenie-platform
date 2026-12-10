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
  'tuning',
  'cloud-credentials',
  'integrations',
  // F8.7 - IdP group -> role mapping (SSO). Sits beside 'integrations': it is
  // federation configuration, not project configuration. Contract kept:
  // 'advanced' stays LAST and 'cm' stays immediately above it.
  'sso',
  // F2.2 - remote state + OpenBao KEKs. Immediately above 'cm' (the two are
  // neighbours by subject matter: where state lives, then how it is sealed).
  'state',
  // F1.5 - configuration management. Contract: 'advanced' stays LAST (it is the
  // home of the destructive project actions), so every new tab goes ABOVE it.
  'cm',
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
