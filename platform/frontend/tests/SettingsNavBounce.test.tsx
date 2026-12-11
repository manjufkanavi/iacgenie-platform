// SPDX-License-Identifier: MPL-2.0
/**
 * P1.2 regression: SPA navigation away from /settings must not be bounced back.
 *
 * Mechanism (verified live against the deployed stack): the router location can
 * change while SettingsPage is STILL rendered - App's renderDashboardLayout()
 * switches on the store's currentView, which may lag the router by one commit.
 * In that window routeParams/searchParams read empty, and the tab-normalization
 * effect used to fire navigate('/settings/<tab>', { replace: true }), stranding
 * the user on the settings page no matter where they clicked (every sidebar
 * destination bounced; only full-page reloads escaped it).
 *
 * The harness below mimics that indirection: both routes render through a shell
 * that switches on useAppStore.currentView, so a stale currentView keeps
 * SettingsPage mounted under the new location for exactly one commit.
 */
import React from 'react';
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, act } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';

import SettingsPage from '../pages/SettingsPage';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';

// Same stubs as SettingsDeepLinks.test.tsx (SettingsPage pulls a deep tree).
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
vi.mock('../pages/BillingPage', () => ({ default: () => <div data-testid="stub-billing-page" /> }));
vi.mock('../pages/DeveloperSettingsPage', () => ({ default: () => <div data-testid="stub-developer-page" /> }));
vi.mock('../pages/AuditLogPage', () => ({ default: () => <div data-testid="stub-audit-log-page" /> }));
vi.mock('../pages/LicensePage', () => ({ default: () => <div data-testid="stub-license-page" /> }));

/** Captures the router's navigate so the test can drive commit A directly. */
let routerNavigate: ((to: string) => void) | null = null;
const NavCapture: React.FC = () => {
    routerNavigate = useNavigate();
    return null;
};

const LocationProbe: React.FC = () => {
    const location = useLocation();
    return <div data-testid="probe-pathname">{location.pathname}</div>;
};

/** Mimics App.tsx: every protected route renders through a shell that switches
 *  on the STORE's currentView, not on the matched route. */
const SwitchableShell: React.FC = () => {
    const view = useAppStore((s) => s.currentView);
    if (view === 'settings') {
        return (
            <>
                <SettingsPage />
                <LocationProbe />
            </>
        );
    }
    return (
        <div data-testid="dummy-other-page">
            <LocationProbe />
        </div>
    );
};

function renderHarness(initialPath: string) {
    return render(
        <MemoryRouter initialEntries={[initialPath]}>
            <NavCapture />
            <Routes>
                <Route path="/settings/:tab" element={<SwitchableShell />} />
                <Route path="/settings" element={<SwitchableShell />} />
                <Route path="/deployments" element={<SwitchableShell />} />
            </Routes>
        </MemoryRouter>,
    );
}

beforeEach(() => {
    routerNavigate = null;
    useAppStore.setState({
        currentView: 'settings',
        currentProject: { id: 'proj-1', name: 'Atlas Infra' } as any,
    });
    useProjectStore.setState({ currentProjectId: 'proj-1' });
    globalThis.fetch = vi.fn(() =>
        Promise.resolve(new Response(JSON.stringify({}), { status: 200, headers: { 'content-type': 'application/json' } })),
    ) as any;
});

describe('P1.2 nav-away bounce regression', () => {
    it('stays on the destination when the router moves off /settings before currentView updates', () => {
        renderHarness('/settings/project');
        expect(screen.getByTestId('probe-pathname')).toHaveTextContent('/settings/project');

        // Commit A: the router pushes /deployments while currentView is STILL
        // 'settings' -> SettingsPage re-renders under the new location with
        // empty route params. Without the pathname guard its normalization
        // effect replace-navigates back to /settings/project here.
        act(() => {
            routerNavigate!('/deployments');
        });

        // Commit B: the store catches up -> the shell renders the other page.
        act(() => {
            useAppStore.setState({ currentView: 'deployments' });
        });

        expect(screen.getByTestId('probe-pathname')).toHaveTextContent('/deployments');
        expect(screen.getByTestId('dummy-other-page')).toBeInTheDocument();
    });

    it('still normalizes an unknown tab when the router IS under /settings', () => {
        renderHarness('/settings/not-a-real-tab');
        // The guard must not disable legitimate normalization.
        expect(screen.getByTestId('probe-pathname')).toHaveTextContent('/settings/project');
    });
});