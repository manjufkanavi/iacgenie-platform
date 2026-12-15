// SPDX-License-Identifier: MPL-2.0
/**
 * Shared nav metadata for the settings surfaces (desktop sidebar AND the
 * mobile pill strip). One source of truth for label + icon so the two
 * responsive renderings never drift. Order matches SETTINGS_TAB_IDS exactly —
 * arrow-key cycling and the "Advanced is LAST" contract both read from it.
 */
import React from 'react';
import {
  ShieldAlert, Sliders, Cloud, Puzzle, Settings, Brain, GitCommit, Users,
  ServerCog, DatabaseBackup, Fingerprint, CreditCard, Code2, FileText, ShieldCheck,
} from 'lucide-react';
import { SettingsTabId } from '../settings/settingsTabs';

export interface SettingsNavItem {
  id: SettingsTabId;
  label: string;
  icon: React.ReactNode;
}

export const SETTINGS_NAV_ITEMS: readonly SettingsNavItem[] = [
  { id: 'project', label: 'Project Info', icon: <Settings className="w-5 h-5" /> },
  { id: 'model-config', label: 'AI Models', icon: <Brain className="w-5 h-5" /> },
  { id: 'git', label: 'Git Repositories', icon: <GitCommit className="w-5 h-5" /> },
  { id: 'team', label: 'Team Members', icon: <Users className="w-5 h-5" /> },
  { id: 'tuning', label: 'Agent Tuning', icon: <Sliders className="w-5 h-5" /> },
  { id: 'cloud-credentials', label: 'Cloud Credentials', icon: <Cloud className="w-5 h-5" /> },
  { id: 'integrations', label: 'Integrations', icon: <Puzzle className="w-5 h-5" /> },
  // F8.7 — IdP group → role mapping (federation configuration).
  { id: 'sso', label: 'SSO', icon: <Fingerprint className="w-5 h-5" /> },
  // F2.2 — remote state + OpenBao KEKs (where state lives, how it is sealed).
  { id: 'state', label: 'State & Encryption', icon: <DatabaseBackup className="w-5 h-5" /> },
  // P2.1 — account-level surfaces folded in from the retired sidebar.
  { id: 'billing', label: 'Billing', icon: <CreditCard className="w-5 h-5" /> },
  { id: 'developer', label: 'Developer API', icon: <Code2 className="w-5 h-5" /> },
  { id: 'audit-log', label: 'Audit Log', icon: <FileText className="w-5 h-5" /> },
  { id: 'license', label: 'Licensing', icon: <ShieldCheck className="w-5 h-5" /> },
  // F1.5 — configuration management (tool choice + repository binding).
  { id: 'cm', label: 'Configuration Management', icon: <ServerCog className="w-5 h-5" /> },
  // U1.5/U1.6 — destructive project actions live HERE and nowhere else.
  { id: 'advanced', label: 'Advanced', icon: <ShieldAlert className="w-5 h-5" /> },
];

const NAV_ITEM_MAP: Record<string, SettingsNavItem> = Object.fromEntries(
  SETTINGS_NAV_ITEMS.map((item) => [item.id, item]),
);

export function getSettingsNavItem(id: string): SettingsNavItem | undefined {
  return NAV_ITEM_MAP[id];
}
