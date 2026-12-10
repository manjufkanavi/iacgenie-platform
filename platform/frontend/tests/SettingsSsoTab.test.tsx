// SPDX-License-Identifier: MPL-2.0
/**
 * U1.6/F8.7 — `/settings/sso` is an address, and it renders the IdP group
 * mapping panel. Sibling panels are stubbed exactly as
 * `SettingsDeepLinks.test.tsx` stubs them, so this test is about ROUTING and
 * REGISTRATION only — the panel's own behaviour lives in
 * `IdpGroupMapping.test.tsx`.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import SettingsPage from '../pages/SettingsPage';
import { SETTINGS_TAB_IDS } from '../settings/settingsTabs';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';

vi.mock('../ModelConfigPanel', () => ({ default: () => <div data-testid="stub-model-config" /> }));
vi.mock('../EditableProjectInfo', () => ({ default: () => <div data-testid="stub-project-info" /> }));
vi.mock('../SettingsPanel', () => ({ default: () => <div data-testid="stub-settings-panel" /> }));
vi.mock('../settings/RepoConfigPanel', () => ({ default: () => <div /> }));
vi.mock('../settings/CloudCredentialsSettings', () => ({ default: () => <div /> }));
vi.mock('../forms/TeamMemberForm', () => ({ default: () => <div /> }));
vi.mock('../forms/IntegrationForm', () => ({ default: () => <div /> }));
vi.mock('../list-items/TeamMemberItem', () => ({ default: () => <div /> }));
vi.mock('../list-items/IntegrationItem', () => ({ default: () => <div /> }));
vi.mock('../settings/CmSettingsPanel', () => ({ default: () => <div /> }));
vi.mock('../settings/StateSettingsPanel', () => ({ default: () => <div /> }));
vi.mock('../settings/DangerZonePanel', () => ({ default: () => <div /> }));
vi.mock('../settings/IdpGroupMappingPanel', () => ({
  default: () => <div data-testid="stub-sso-panel" />,
}));

function renderSettingsAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/settings" element={<SettingsPage />} />
        <Route path="/settings/:tab" element={<SettingsPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Atlas Infra' } as any });
  useProjectStore.setState({ currentProjectId: 'proj-1' });
  globalThis.fetch = vi.fn(() =>
    Promise.resolve(new Response(JSON.stringify({}), { status: 200, headers: { 'content-type': 'application/json' } })),
  ) as any;
});

describe('Settings › SSO tab', () => {
  it('renders the IdP mapping panel when the URL asks for /settings/sso', () => {
    renderSettingsAt('/settings/sso');
    expect(screen.getByTestId('stub-sso-panel')).toBeInTheDocument();
    expect(screen.getByTestId('settings-nav-sso')).toBeInTheDocument();
  });

  it('marks the SSO tab as selected while it is open', () => {
    renderSettingsAt('/settings/sso');
    expect(screen.getByTestId('settings-nav-sso')).toHaveAttribute('aria-selected', 'true');
  });

  it('keeps the tab registered between integrations and state', () => {
    expect(SETTINGS_TAB_IDS.indexOf('sso')).toBeGreaterThan(SETTINGS_TAB_IDS.indexOf('integrations'));
    expect(SETTINGS_TAB_IDS.indexOf('sso')).toBeLessThan(SETTINGS_TAB_IDS.indexOf('state'));
  });
});
