// SPDX-License-Identifier: MPL-2.0
/**
 * P2.1 — nav consolidation verify gate: the desktop rail is a flat list of
 * SIX destinations (Dashboard, Generate, Runs, Deployments, Drift, Settings)
 * plus the Sign Out footer. T8 folds Proposals into Drift — the guarded
 * remediation inbox lives inside the Drift Workspace. Sections are gone; retired surfaces (Session
 * Manager, Human Review, Billing, Developer, Audit Log, Licensing, Team
 * Members, Usage Analytics, Docs, Architect, Import, Recipes)
 * no longer occupy top-level nav slots — they survive as redirects and
 * Settings tabs instead.
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

import Sidebar from '../layout/Sidebar';
import { NAV_ITEM_LABELS } from '../constants/navigation';
import { useAppStore } from '../store/useAppStore';
import type { View } from '../types';

vi.mock('react-hot-toast', () => ({
  default: Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() }),
}));

const SIX_ITEMS = [
  'dashboard',
  'generator',
  'pipeline-dashboard',
  'deployments',
  'drift',
  'settings',
] as const;

const RETIRED_SLOTS = [
  'session-manager',
  'billing',
  'developer',
  'audit-log',
  'human-review',
  'team-members',
  'license',
  'usage-analytics',
  'docs',
  'architect',
  'import',
  'recipe-gallery',
  'drift-inbox',
  'proposals-inbox',
] as const;

beforeEach(() => {
  useAppStore.setState({ currentView: 'dashboard' as View });
});

describe('P2.1 sidebar consolidation', () => {
  it('renders exactly the six canonical items plus Sign Out', () => {
    render(<Sidebar />);

    for (const viewName of SIX_ITEMS) {
      expect(screen.getByTestId(`sidebar-item-${viewName}`)).toBeInTheDocument();
    }
    expect(screen.getByTestId('sidebar-item-signout')).toBeInTheDocument();

    const allItems = document.querySelectorAll('[data-testid^="sidebar-item-"]');
    // Six destinations + the Sign Out footer — nothing else.
    expect(allItems).toHaveLength(7);
  });

  it('has no collapsed sections or toggles left', () => {
    render(<Sidebar />);

    expect(document.querySelectorAll('[data-testid^="sidebar-section-toggle"]')).toHaveLength(0);
    expect(document.querySelectorAll('[data-testid^="sidebar-section-"]')).toHaveLength(0);
  });

  it('retires the old surfaces from the rail', () => {
    render(<Sidebar />);

    for (const viewName of RETIRED_SLOTS) {
      expect(screen.queryByTestId(`sidebar-item-${viewName}`)).toBeNull();
    }
  });

  it('labels every item from NAV_ITEM_LABELS with the new vocabulary', () => {
    render(<Sidebar />);

    const sidebar = screen.getByTestId('sidebar');
    expect(sidebar.textContent).toContain(NAV_ITEM_LABELS.generator); // "Generate"
    expect(sidebar.textContent).toContain(NAV_ITEM_LABELS.drift);     // "Drift"
    expect(sidebar.textContent).toContain(NAV_ITEM_LABELS.settings);  // "Settings"
    expect(sidebar.textContent).not.toMatch(/Session Manager|Human Review|Drift Inbox|Project Settings/i);
  });
});
