// SPDX-License-Identifier: MPL-2.0
/**
 * F8.7 — Settings ▸ SSO: the IdP group → role mapping editor.
 *
 * Doubling strategy cloned from `CmSettingsPanel.test.tsx`: the service is a
 * hoisted double (no fetch, no network) and `useAbilities` is mocked so the
 * PERMISSION state is chosen by the test rather than by whatever the abilities
 * endpoint would have said. Assertions are behavioural:
 *
 *   1. the panel says out loud that a mapping is a SUGGESTION (the app DB wins),
 *   2. saving posts the group + role and reloads the table,
 *   3. the claim names the resolver reads are surfaced (the first thing to check
 *      when "I added the group and nothing happened"),
 *   4. below the admin floor the editor is replaced by PermissionDenied and the
 *      row controls disappear — reads stay available,
 *   5. removing a row calls the DELETE verb,
 *   6. the tab registry gained 'sso' WITHOUT disturbing the shipped contract
 *      ('advanced' last, 'cm' immediately above it).
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import IdpGroupMappingPanel from '../settings/IdpGroupMappingPanel';
import { SETTINGS_TAB_IDS } from '../settings/settingsTabs';

const svc = vi.hoisted(() => ({
  list: vi.fn(),
  upsert: vi.fn(),
  update: vi.fn(),
  remove: vi.fn(),
  previewMine: vi.fn(),
}));

const abilities = vi.hoisted(() => ({ can: vi.fn(), source: 'server' as string }));

vi.mock('../services/idpMappingService', () => ({
  __esModule: true,
  idpMappingService: {
    list: (...args: unknown[]) => svc.list(...args),
    upsert: (...args: unknown[]) => svc.upsert(...args),
    update: (...args: unknown[]) => svc.update(...args),
    remove: (...args: unknown[]) => svc.remove(...args),
    previewMine: (...args: unknown[]) => svc.previewMine(...args),
  },
  default: { list: (...args: unknown[]) => svc.list(...args) },
}));

vi.mock('../hooks/useAbilities', () => ({
  __esModule: true,
  useAbilities: () => ({
    can: (action: string) => abilities.can(action),
    isDestructive: () => false,
    role: 'admin',
    source: abilities.source,
    overrides: [],
    loading: false,
    error: null,
    refresh: async () => undefined,
  }),
}));

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

const LISTING = {
  items: [
    {
      id: 'map-1',
      group: 'platform-leads',
      role: 'admin',
      enabled: true,
      note: 'Realm leads',
      created_at: null,
      updated_at: null,
    },
    {
      id: 'map-2',
      group: 'contractors',
      role: 'viewer',
      enabled: false,
      note: null,
      created_at: null,
      updated_at: null,
    },
  ],
  total: 2,
  limit: 200,
  offset: 0,
  consulted_claims: ['realm_groups', 'groups'],
  mapping_enabled: true,
  assignable_roles: ['owner', 'admin', 'member', 'viewer'],
};

beforeEach(() => {
  // Spies are module-hoisted: clear them so one test's traffic cannot inflate
  // the next test's call counts.
  vi.clearAllMocks();
  svc.list.mockResolvedValue(LISTING);
  svc.upsert.mockResolvedValue({ ...LISTING.items[0], group: 'platform-leads' });
  svc.update.mockResolvedValue(LISTING.items[0]);
  svc.remove.mockResolvedValue(undefined);
  abilities.can.mockReturnValue(true);
  abilities.source = 'server';
});

describe('IdP group mapping panel', () => {
  it('states plainly that a mapping is a suggestion, not a grant', async () => {
    render(<IdpGroupMappingPanel />);
    await waitFor(() => expect(screen.getByTestId('idp-mapping-list-card')).toBeInTheDocument());
    expect(screen.getByTestId('idp-mapping-truth-banner')).toHaveTextContent(/suggestions only/i);
    expect(screen.getByTestId('idp-mapping-truth-banner')).toHaveTextContent(/always win/i);
  });

  it('lists configured mappings with their suggested role', async () => {
    render(<IdpGroupMappingPanel />);
    await waitFor(() => expect(screen.getAllByTestId('idp-mapping-row')).toHaveLength(2));
    expect(screen.getByText('platform-leads')).toBeInTheDocument();
    expect(screen.getByText(/suggests Admin/i)).toBeInTheDocument();
    expect(screen.getByText(/suggests Viewer/i)).toBeInTheDocument();
    // The parked row is labelled as disabled rather than silently shown.
    expect(screen.getByText('disabled')).toBeInTheDocument();
  });

  it('surfaces the claim names the resolver actually consults', async () => {
    render(<IdpGroupMappingPanel />);
    const claims = await screen.findByTestId('idp-mapping-claims');
    expect(claims).toHaveTextContent('realm_groups');
    expect(claims).toHaveTextContent('groups');
    expect(claims).toHaveTextContent('IDP_GROUP_CLAIMS');
  });

  it('warns when the lookup is switched off server-side', async () => {
    svc.list.mockResolvedValue({ ...LISTING, mapping_enabled: false });
    render(<IdpGroupMappingPanel />);
    expect(await screen.findByTestId('idp-mapping-disabled-note')).toHaveTextContent(
      'IDP_GROUP_MAPPING_ENABLED=false',
    );
  });

  it('saves a mapping with the trimmed group and the chosen role', async () => {
    const user = userEvent.setup();
    render(<IdpGroupMappingPanel />);
    await screen.findAllByTestId('idp-mapping-row');

    await user.type(screen.getByTestId('idp-mapping-group-input'), '  platform-engineers  ');
    await user.selectOptions(screen.getByLabelText(/Suggested role/i), 'member');
    await user.click(screen.getByTestId('idp-mapping-save'));

    await waitFor(() =>
      expect(svc.upsert).toHaveBeenCalledWith(
        expect.objectContaining({ group: 'platform-engineers', role: 'member' }),
      ),
    );
    await waitFor(() => expect(svc.list).toHaveBeenCalledTimes(2));
  });

  it('refuses to post an empty group name', async () => {
    const user = userEvent.setup();
    render(<IdpGroupMappingPanel />);
    await screen.findAllByTestId('idp-mapping-row');

    await user.click(screen.getByTestId('idp-mapping-save'));
    expect(svc.upsert).not.toHaveBeenCalled();
  });

  it('shows the caller’s own groups on demand', async () => {
    const user = userEvent.setup();
    svc.previewMine.mockResolvedValue({
      groups: ['/iacgenie/platform-leads'],
      consulted_claims: ['realm_groups', 'groups'],
      mapping_enabled: true,
      suggested_role: 'admin',
      matched_group: 'platform-leads',
      matched_groups: ['platform-leads'],
    });
    render(<IdpGroupMappingPanel />);
    await screen.findAllByTestId('idp-mapping-row');

    await user.click(screen.getByTestId('idp-mapping-preview-button'));
    const preview = await screen.findByTestId('idp-mapping-preview');
    expect(preview).toHaveTextContent('/iacgenie/platform-leads');
    expect(preview).toHaveTextContent('admin');
  });

  it('reports a failed load with the server’s sentence instead of an empty table', async () => {
    svc.list.mockRejectedValue(new Error('The IdP group mapping store is unavailable'));
    render(<IdpGroupMappingPanel />);
    expect(await screen.findByTestId('idp-mapping-error')).toHaveTextContent('unavailable');
    expect(screen.queryByTestId('idp-mapping-empty')).not.toBeInTheDocument();
  });

  it('hides the editor below the admin floor but keeps the table readable', async () => {
    abilities.can.mockReturnValue(false);
    render(<IdpGroupMappingPanel />);
    const denied = await screen.findByTestId('permission-denied');
    expect(denied).toHaveAttribute('data-action', 'identity:mapping-manage');
    expect(screen.queryByTestId('idp-mapping-form-card')).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getAllByTestId('idp-mapping-row')).toHaveLength(2));
    expect(screen.queryByTestId('idp-mapping-delete-map-1')).not.toBeInTheDocument();
  });

  it('says so when permissions could not be confirmed', async () => {
    abilities.can.mockReturnValue(false);
    abilities.source = 'unknown';
    render(<IdpGroupMappingPanel />);
    expect(await screen.findByTestId('permission-denied')).toHaveAttribute(
      'data-certainty',
      'unknown',
    );
  });

  it('removes a mapping through the DELETE verb', async () => {
    const user = userEvent.setup();
    render(<IdpGroupMappingPanel />);
    await screen.findAllByTestId('idp-mapping-row');

    await user.click(screen.getByTestId('idp-mapping-delete-map-1'));
    await waitFor(() => expect(svc.remove).toHaveBeenCalledWith('map-1'));
  });

  it('parks a mapping without deleting it', async () => {
    const user = userEvent.setup();
    render(<IdpGroupMappingPanel />);
    await screen.findAllByTestId('idp-mapping-row');

    await user.click(screen.getByTestId('idp-mapping-toggle-map-1'));
    await waitFor(() => expect(svc.update).toHaveBeenCalledWith('map-1', { enabled: false }));
  });

  it('explains an empty configuration honestly', async () => {
    svc.list.mockResolvedValue({ ...LISTING, items: [], total: 0 });
    render(<IdpGroupMappingPanel />);
    expect(await screen.findByTestId('idp-mapping-empty')).toHaveTextContent(/No mappings configured/i);
  });
});

describe('settings tab registry (F8.7)', () => {
  it('registers the sso tab without disturbing the shipped ordering contract', () => {
    expect(SETTINGS_TAB_IDS).toContain('sso');
    // Contract from tests/SettingsDeepLinks.test.tsx: 'advanced' stays LAST and
    // destructive actions live there. t_ee25c366 — the 'sandbox' tab now sits
    // between 'cm' and 'advanced', so assert the ordering invariant (cm above
    // the danger zone) instead of cm/advanced adjacency, which no longer holds.
    expect(SETTINGS_TAB_IDS[SETTINGS_TAB_IDS.length - 1]).toBe('advanced');
    expect(SETTINGS_TAB_IDS.indexOf('cm')).toBeLessThan(SETTINGS_TAB_IDS.indexOf('advanced'));
    // SSO belongs beside the other federation/integration configuration.
    expect(SETTINGS_TAB_IDS.indexOf('sso')).toBe(SETTINGS_TAB_IDS.indexOf('integrations') + 1);
  });
});
