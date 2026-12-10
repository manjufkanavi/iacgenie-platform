// SPDX-License-Identifier: MPL-2.0
/**
 * F8.6 — the org switcher.
 *
 * THREE things are pinned here, and none of them are cosmetic:
 *   1. MOUNT DISCIPLINE (U0.7). The switcher exists exactly once, in the top
 *      bar, beside `<ProjectDropdown/>`. A second copy in the mobile chrome
 *      would drift out of sync the first time somebody restyles one.
 *   2. STORE MIRROWING. `orgs / currentOrg / setCurrentOrgId / listOrgs` behave
 *      like their project twins: fresh API data wins, the cached roster is the
 *      offline floor, a failed load records `orgError` instead of exploding.
 *   3. HONEST FAILURE (§U0.4). A roster that could not be loaded says so and
 *      offers a retry — it never renders as "you have no organizations".
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';

import OrgSwitcher from '../layout/OrgSwitcher';
import { useAppStore } from '../store/useAppStore';
import { orgService, type Organization } from '../services/orgService';

vi.mock('../services/orgService', () => ({
  orgService: { listOrganizations: vi.fn() },
  default: { listOrganizations: vi.fn() },
}));

const ACME: Organization = { id: 'org-acme', name: 'Acme Corp', slug: 'acme', role: 'owner' };
const GLOBEX: Organization = { id: 'org-globex', name: 'Globex', slug: 'globex', role: 'admin' };

const readSource = (relativePath: string): string =>
  readFileSync(resolve(process.cwd(), relativePath), 'utf8');

// Captured BEFORE any test swaps in spies: the store-mirror specs below drive
// the REAL actions, not the recording doubles the component specs install.
const REAL_LIST_ORGS = useAppStore.getState().listOrgs;
const REAL_SET_CURRENT_ORG_ID = useAppStore.getState().setCurrentOrgId;

const openMenu = async () => {
  fireEvent.click(screen.getByTestId('top-bar-org-switcher'));
  return screen.findByTestId('org-switcher-menu');
};

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  useAppStore.setState({
    orgs: [],
    currentOrg: null,
    isLoadingOrgs: false,
    orgError: null,
    listOrgs: vi.fn(),
    setCurrentOrgId: vi.fn(),
  });
});

describe('mount discipline (one switcher, one place)', () => {
  it('mounts beside the project dropdown in the top bar', () => {
    const source = readSource('layout/TopBar.tsx');
    expect(source).toMatch(/import OrgSwitcher from '\.\/OrgSwitcher'/);
    expect(source.match(/<OrgSwitcher\s*\/>/g)).toHaveLength(1);
    // Beside, not somewhere else: same flex row as the project switcher.
    const orgAt = source.indexOf('<OrgSwitcher');
    const projectAt = source.indexOf('<ProjectDropdown');
    expect(orgAt).toBeGreaterThan(-1);
    expect(Math.abs(orgAt - projectAt)).toBeLessThan(400);
  });

  it('is not duplicated into the mobile or shell chrome', () => {
    for (const file of ['layout/MobileNav.tsx', 'layout/LayoutShell.tsx', 'layout/Header.tsx']) {
      expect(readSource(file), `${file} must not rebuild the switcher`).not.toContain('OrgSwitcher');
    }
  });
});

describe('switcher behaviour', () => {
  it('loads the roster once on mount', () => {
    render(<OrgSwitcher />);
    expect(useAppStore.getState().listOrgs).toHaveBeenCalledTimes(1);
  });

  it('names the current organization on the trigger', () => {
    useAppStore.setState({ orgs: [ACME, GLOBEX], currentOrg: ACME });
    render(<OrgSwitcher />);
    expect(screen.getByTestId('top-bar-org-switcher')).toHaveTextContent('Acme Corp');
  });

  it('lists every organization with its role and asks the store to switch', async () => {
    const setCurrentOrgId = vi.fn();
    useAppStore.setState({ orgs: [ACME, GLOBEX], currentOrg: ACME, setCurrentOrgId });
    render(<OrgSwitcher />);

    const menu = await openMenu();
    const globex = within(menu).getByTestId('org-option-org-globex');
    expect(globex).toHaveTextContent('Globex');
    expect(globex).toHaveTextContent('Admin');

    fireEvent.click(globex);
    await waitFor(() => expect(setCurrentOrgId).toHaveBeenCalledWith('org-globex'));
    await waitFor(() => expect(screen.queryByTestId('org-switcher-menu')).not.toBeInTheDocument());
  });

  it('says so when there are no organizations yet', async () => {
    render(<OrgSwitcher />);
    const menu = await openMenu();
    expect(within(menu).getByTestId('org-switcher-empty')).toHaveTextContent('No organizations yet');
  });

  it('surfaces a failed roster load instead of implying emptiness', async () => {
    const listOrgs = vi.fn();
    useAppStore.setState({ orgError: 'Failed to fetch organizations', listOrgs });
    render(<OrgSwitcher />);

    const menu = await openMenu();
    const errorBox = within(menu).getByTestId('org-switcher-error');
    expect(errorBox).toHaveTextContent('Failed to fetch organizations');
    expect(within(menu).queryByTestId('org-switcher-empty')).not.toBeInTheDocument();

    fireEvent.click(within(errorBox).getByRole('button', { name: /try again/i }));
    expect(listOrgs).toHaveBeenCalled();
  });

  it('disables the trigger while the roster is in flight', () => {
    useAppStore.setState({ isLoadingOrgs: true });
    render(<OrgSwitcher />);
    expect(screen.getByTestId('top-bar-org-switcher')).toBeDisabled();
  });
});

describe('store mirror of the projects pattern', () => {
  beforeEach(() => {
    useAppStore.setState({ listOrgs: REAL_LIST_ORGS, setCurrentOrgId: REAL_SET_CURRENT_ORG_ID });
  });

  it('listOrgs fills orgs, remembers the cached choice and clears the error', async () => {
    (orgService.listOrganizations as ReturnType<typeof vi.fn>).mockResolvedValue({
      items: [ACME, GLOBEX],
      total: 2,
      limit: 200,
      offset: 0,
    });
    localStorage.setItem('currentOrgId', 'org-globex');

    await useAppStore.getState().listOrgs();

    const state = useAppStore.getState();
    expect(state.orgs.map((org) => org.id)).toEqual(['org-acme', 'org-globex']);
    expect(state.currentOrg?.id).toBe('org-globex');
    expect(state.orgError).toBeNull();
    expect(state.isLoadingOrgs).toBe(false);
    expect(localStorage.getItem('orgs')).toContain('Acme Corp');
  });

  it('falls back to the cached roster and records the failure when the API is down', async () => {
    (orgService.listOrganizations as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error('network down'),
    );
    localStorage.setItem('orgs', JSON.stringify([ACME]));

    await useAppStore.getState().listOrgs();

    const state = useAppStore.getState();
    expect(state.orgs.map((org) => org.id)).toEqual(['org-acme']);
    expect(state.currentOrg?.id).toBe('org-acme');
    expect(state.orgError).toBe('network down');
  });

  it('setCurrentOrgId switches to a known org and persists the selection', async () => {
    useAppStore.setState({ orgs: [ACME, GLOBEX], currentOrg: ACME });

    await useAppStore.getState().setCurrentOrgId('org-globex');

    expect(useAppStore.getState().currentOrg?.id).toBe('org-globex');
    expect(localStorage.getItem('currentOrgId')).toBe('org-globex');
  });

  it('setCurrentOrgId refuses an id the roster does not contain', async () => {
    (orgService.listOrganizations as ReturnType<typeof vi.fn>).mockResolvedValue({
      items: [ACME],
      total: 1,
      limit: 200,
      offset: 0,
    });
    useAppStore.setState({ orgs: [ACME], currentOrg: ACME });

    await useAppStore.getState().setCurrentOrgId('org-phantom');

    // Trusting a stale localStorage id would point the UI at a tenant the user
    // cannot see, so the selection stays where it provably was.
    expect(useAppStore.getState().currentOrg?.id).toBe('org-acme');
    expect(localStorage.getItem('currentOrgId')).not.toBe('org-phantom');
  });
});
