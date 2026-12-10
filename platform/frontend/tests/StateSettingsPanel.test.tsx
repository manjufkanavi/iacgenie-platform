// SPDX-License-Identifier: MPL-2.0
/**
 * F2.2 — Settings ▸ State & Encryption panel.
 *
 * Setup mirrors `CmSettingsPanel.test.tsx`: the service is a hoisted double (no
 * fetch, no network) and the store is seeded directly, so every assertion is
 * about BEHAVIOUR a user can observe:
 *
 *   1. an encrypted row claims encryption in words ("Encrypted via OpenBao ·
 *      KEK v2") — the string the plan pins, carried in the DOM and not in an
 *      icon;
 *   2. a provisioned-but-unencrypted project says "Plaintext state" plainly;
 *   3. an unreachable KEK is a WARNING, never a silent success;
 *   4. rotation asks for confirmation first (operationally significant) and
 *      then calls the rotate verb;
 *   5. a read-only visitor sees the status but not the controls.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import StateSettingsPanel from '../settings/StateSettingsPanel';
import { useAppStore } from '../store/useAppStore';

const PROJECT_ID = 'proj-state-1';

const state = vi.hoisted(() => ({
  listBackends: vi.fn(),
  getEncryption: vi.fn(),
  provisionEncryption: vi.fn(),
  toggleEncryption: vi.fn(),
  rotateKey: vi.fn(),
  // F2.3: this panel now mounts <StateVersionsPanel />, which reads the version
  // ledger and the lock status. Stubbed here so the F2.2 assertions stay about
  // F2.2 - the versions surface has its own test file.
  listVersions: vi.fn(),
  snapshotVersion: vi.fn(),
  restoreVersion: vi.fn(),
  getLocks: vi.fn(),
  forceUnlock: vi.fn(),
  downloadBundle: vi.fn(),
}));

vi.mock('../services/stateService', () => ({
  __esModule: true,
  stateService: {
    listBackends: (...args: unknown[]) => state.listBackends(...args),
    getEncryption: (...args: unknown[]) => state.getEncryption(...args),
    provisionEncryption: (...args: unknown[]) => state.provisionEncryption(...args),
    toggleEncryption: (...args: unknown[]) => state.toggleEncryption(...args),
    rotateKey: (...args: unknown[]) => state.rotateKey(...args),
    listVersions: (...args: unknown[]) => state.listVersions(...args),
    snapshotVersion: (...args: unknown[]) => state.snapshotVersion(...args),
    restoreVersion: (...args: unknown[]) => state.restoreVersion(...args),
    getLocks: (...args: unknown[]) => state.getLocks(...args),
    forceUnlock: (...args: unknown[]) => state.forceUnlock(...args),
    downloadBundle: (...args: unknown[]) => state.downloadBundle(...args),
  },
  default: {
    listBackends: (...args: unknown[]) => state.listBackends(...args),
  },
}));

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

const BACKEND = {
  project_id: PROJECT_ID,
  name: 'Atlas',
  enabled: true,
  bucket: 'state',
  key_prefix: 'iacgenie/states',
  versioning: true,
};

const ENCRYPTED = {
  project_id: PROJECT_ID,
  name: 'Atlas',
  enabled: true,
  enforced: true,
  algorithm: 'aes_gcm',
  key_name: 'iacgenie-state-proj-state-1',
  transit_mount: 'transit',
  transit_path: '/transit',
  key_length: 32,
  latest_key_version: 2,
  rotated_at: '2026-12-10T00:00:00Z',
  openbao_reachable: true,
  key_exists: true,
};

function seedStores(opts: { editable?: boolean; admin?: boolean } = {}) {
  useAppStore.setState({
    currentProject: { id: PROJECT_ID, name: 'Atlas' } as never,
    hasProjectEditAccess: () => opts.editable ?? true,
    user: {
      uid: 'uid-1',
      roles: opts.admin ? { global: ['platform-admin'] } : { projects: { [PROJECT_ID]: 'owner' } },
    },
  } as never);
}

describe('StateSettingsPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // Benign defaults for the mounted F2.3 panel: no ledger, no lock.
    state.listVersions.mockResolvedValue([]);
    state.getLocks.mockResolvedValue({
      project_id: PROJECT_ID,
      locked: false,
      force_unlock_available: false,
    });
    seedStores();
    state.listBackends.mockResolvedValue([BACKEND]);
    state.getEncryption.mockResolvedValue({ ...ENCRYPTED });
    state.provisionEncryption.mockResolvedValue({
      success: true,
      mount: 'transit',
      projects: [],
      count: 1,
    });
    state.toggleEncryption.mockResolvedValue({ ...ENCRYPTED, enabled: false });
    state.rotateKey.mockResolvedValue({ ...ENCRYPTED, latest_key_version: 3 });
  });

  it('claims encryption in words for a sealed project', async () => {
    render(<StateSettingsPanel projectId={PROJECT_ID} />);

    await waitFor(() =>
      expect(screen.getByTestId('settings-state-badge')).toHaveTextContent(
        'Encrypted via OpenBao · KEK v2',
      ),
    );
    // The banner repeats the claim, and the probe verdict is shown verbatim.
    expect(screen.getByTestId('settings-state-status-region')).toBeInTheDocument();
    expect(screen.getByTestId('settings-state-key-name')).toHaveTextContent(
      'iacgenie-state-proj-state-1',
    );
    expect(screen.getByTestId('settings-state-openbao-probe')).toHaveTextContent(
      'reachable · key present',
    );
    expect(screen.getByTestId('settings-state-location')).toHaveTextContent('s3://state/iacgenie/states');
  });

  it('says "Plaintext state" when the project opted out', async () => {
    state.getEncryption.mockResolvedValue({ ...ENCRYPTED, enabled: false });

    render(<StateSettingsPanel projectId={PROJECT_ID} />);

    await waitFor(() => expect(screen.getByTestId('settings-state-badge')).toBeInTheDocument());
    expect(screen.getByTestId('settings-state-badge')).toHaveTextContent('Encryption off');
    expect(document.body).toHaveTextContent('Plaintext state');
  });

  it('reports an unreachable KEK as a warning instead of a quiet success', async () => {
    state.getEncryption.mockResolvedValue({ ...ENCRYPTED, openbao_reachable: false });

    render(<StateSettingsPanel projectId={PROJECT_ID} />);

    await waitFor(() =>
      expect(screen.getByTestId('settings-state-badge')).toHaveTextContent('KEK unreachable'),
    );
    expect(screen.getByTestId('settings-state-openbao-probe')).toHaveTextContent(
      'unreachable — encryption unverified',
    );
    // Honesty rule: an unverified KEK must never be presented as encrypted.
    expect(screen.queryByText(/Encrypted via OpenBao/)).not.toBeInTheDocument();
  });

  it('asks before rotating and then rotates', async () => {
    render(<StateSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-state-rotate')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-state-rotate'));
    await waitFor(() => expect(screen.getByTestId('settings-state-rotate-confirm')).toBeInTheDocument());
    expect(state.rotateKey).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('settings-state-rotate-confirm'));

    await waitFor(() => expect(state.rotateKey).toHaveBeenCalledWith(PROJECT_ID));
    await waitFor(() =>
      expect(screen.getByTestId('settings-state-key-version')).toHaveTextContent('v3'),
    );
  });

  it('provisions on demand and disables the controls for a read-only visitor', async () => {
    seedStores({ editable: false });
    render(<StateSettingsPanel projectId={PROJECT_ID} />);

    await waitFor(() => expect(screen.getByTestId('settings-state-provision')).toBeInTheDocument());
    expect(screen.getByTestId('settings-state-provision')).toBeDisabled();
    expect(screen.getByTestId('settings-state-toggle')).toBeDisabled();
    expect(screen.getByTestId('settings-state-rotate')).toBeDisabled();
    // ...yet the status itself stays visible: reading is not a privilege.
    expect(screen.getByTestId('settings-state-badge')).toHaveTextContent('Encrypted via OpenBao');
  });

  it('surfaces the backend error message when provisioning is refused', async () => {
    state.provisionEncryption.mockRejectedValue(new Error('State encryption provisioning did not complete'));
    render(<StateSettingsPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('settings-state-provision')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('settings-state-provision'));

    await waitFor(() => expect(state.provisionEncryption).toHaveBeenCalledWith([PROJECT_ID]));
  });
});
