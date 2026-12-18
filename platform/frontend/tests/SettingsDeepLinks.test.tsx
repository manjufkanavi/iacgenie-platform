// SPDX-License-Identifier: MPL-2.0
/**
 * U1.6 — settings tabs are addresses: /settings/<tab> loads that tab, clicking a
 * tab rewrites the URL, and anything unknown bounces to the first tab.
 */
import React from 'react';
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import SettingsPage from '../pages/SettingsPage';
import { SETTINGS_TAB_IDS } from '../settings/settingsTabs';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';

vi.mock('../ModelConfigPanel', () => ({ default: () => <div data-testid="stub-model-config-panel" /> }));
vi.mock('../EditableProjectInfo', () => ({ default: () => <div data-testid="stub-editable-project-info" /> }));
vi.mock('../SettingsPanel', () => ({ default: () => <div data-testid="stub-settings-panel" /> }));
vi.mock('../settings/RepoConfigPanel', () => ({ default: () => <div data-testid="stub-repo-panel" /> }));
vi.mock('../settings/CloudCredentialsSettings', () => ({ default: () => <div /> }));
vi.mock('../forms/TeamMemberForm', () => ({ default: () => <div /> }));
vi.mock('../forms/IntegrationForm', () => ({ default: () => <div /> }));
vi.mock('../list-items/TeamMemberItem', () => ({ default: () => <div /> }));
vi.mock('../list-items/IntegrationItem', () => ({ default: () => <div /> }));
vi.mock('../settings/CmSettingsPanel', () => ({ default: () => <div data-testid="stub-cm-panel" /> }));
// P2.1 — SettingsPage now imports four embedded account pages; neither suite
// visits those tabs, so cheap stubs keep real service trees out of these runs.
vi.mock('../pages/DeveloperSettingsPage', () => ({ default: () => <div data-testid="stub-developer-page" /> }));
vi.mock('../pages/AuditLogPage', () => ({ default: () => <div data-testid="stub-audit-log-page" /> }));
vi.mock('../pages/LicensePage', () => ({ default: () => <div data-testid="stub-license-page" /> }));

/** Reads the router's current pathname so tests can assert on the URL itself. */
const LocationProbe: React.FC = () => {
  const location = useLocation();
  return <div data-testid="probe-pathname">{location.pathname}</div>;
};

function renderSettings(initialPath: string) {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <Routes>
        <Route path="/settings" element={<><SettingsPage /><LocationProbe /></>} />
        <Route path="/settings/:tab" element={<><SettingsPage /><LocationProbe /></>} />
      </Routes>
    </MemoryRouter>,
  );
}

const activeTabId = () =>
  within(screen.getByTestId('settings-nav-tabs')).getAllByRole('tab').find((tab) => tab.getAttribute('aria-selected') === 'true')
    ?.getAttribute('data-testid');

beforeEach(() => {
  useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Atlas Infra' } as any });
  useProjectStore.setState({ currentProjectId: 'proj-1' });
  globalThis.fetch = vi.fn(() =>
    Promise.resolve(new Response(JSON.stringify({}), { status: 200, headers: { 'content-type': 'application/json' } })),
  ) as any;
});

describe('settings deep links', () => {
  it('renders the Advanced tab when the URL asks for it', () => {
    renderSettings('/settings/advanced');
    expect(activeTabId()).toBe('settings-nav-advanced');
    expect(screen.getByTestId('danger-zone-panel')).toBeInTheDocument();
    expect(screen.getByTestId('probe-pathname')).toHaveTextContent('/settings/advanced');
  });

  it('renders the Models tab from the URL', () => {
    renderSettings('/settings/model-config');
    expect(activeTabId()).toBe('settings-nav-model-config');
    expect(screen.getByTestId('stub-model-config-panel')).toBeInTheDocument();
  });

  it('redirects an unknown tab to the first tab', async () => {
    renderSettings('/settings/not-a-real-tab');
    await waitFor(() => expect(screen.getByTestId('probe-pathname')).toHaveTextContent('/settings/project'));
    expect(activeTabId()).toBe('settings-nav-project');
  });

  it('lands on the first tab when no tab is supplied', async () => {
    renderSettings('/settings');
    await waitFor(() => expect(screen.getByTestId('probe-pathname')).toHaveTextContent('/settings/project'));
    expect(activeTabId()).toBe('settings-nav-project');
  });

  it('rewrites the URL (replace) when a tab is clicked', async () => {
    const user = userEvent.setup();
    renderSettings('/settings/project');

    await user.click(screen.getByTestId('settings-nav-integrations'));
    await waitFor(() => expect(screen.getByTestId('probe-pathname')).toHaveTextContent('/settings/integrations'));
    expect(activeTabId()).toBe('settings-nav-integrations');

    await user.click(screen.getByTestId('settings-nav-advanced'));
    await waitFor(() => expect(screen.getByTestId('probe-pathname')).toHaveTextContent('/settings/advanced'));
    expect(screen.getByTestId('danger-zone-panel')).toBeInTheDocument();
  });

  it('still understands the legacy ?section= bookmark', () => {
    renderSettings('/settings?section=git');
    expect(activeTabId()).toBe('settings-nav-git');
  });

  // F1.5 — configuration management joins the tab registry.
  // t_ee25c366 — sandbox operations tab inserted between cm and advanced.
  it('registers the cm and sandbox tabs before advanced', () => {
    expect(SETTINGS_TAB_IDS).toContain('cm');
    expect(SETTINGS_TAB_IDS).toContain('sandbox');
    // Contract: 'advanced' stays LAST (destructive actions live there).
    expect(SETTINGS_TAB_IDS[SETTINGS_TAB_IDS.length - 1]).toBe('advanced');
    // cm comes before sandbox, which comes before advanced.
    expect(SETTINGS_TAB_IDS.indexOf('cm')).toBeLessThan(SETTINGS_TAB_IDS.indexOf('sandbox'));
    expect(SETTINGS_TAB_IDS.indexOf('sandbox')).toBe(SETTINGS_TAB_IDS.indexOf('advanced') - 1);
  });

  it('renders the Configuration Management tab from the URL', () => {
    renderSettings('/settings/cm');
    expect(activeTabId()).toBe('settings-nav-cm');
    expect(screen.getByTestId('stub-cm-panel')).toBeInTheDocument();
  });
});
