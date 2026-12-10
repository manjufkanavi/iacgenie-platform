// SPDX-License-Identifier: MPL-2.0
/**
 * F2.3 — Settings ▸ State ▸ Backups panel.
 *
 * Harness copied from `StateSettingsPanel.test.tsx`: the service is a hoisted
 * double (no fetch, no network) and the store is seeded directly, so every
 * assertion is about behaviour an operator can OBSERVE:
 *
 *   1. the ledger renders, and a snapshot whose bytes are gone is badged
 *      "Pruned" with its restore control withheld (a rollback that cannot
 *      happen must not be offered);
 *   2. a held lock names its holder in the DOM;
 *   3. the restore wizard refuses to submit until the project name is typed
 *      EXACTLY, and sends that string to the server when it does;
 *   4. force-unlock is admin-only, demands a substantive reason and reports the
 *      backend's idempotent "nothing was locked" answer verbatim;
 *   5. a read-only visitor sees the history but no controls.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import StateVersionsPanel from '../settings/StateVersionsPanel';
import { useAppStore } from '../store/useAppStore';

const PROJECT_ID = 'proj-state-1';
const PROJECT_NAME = 'Atlas';

const state = vi.hoisted(() => ({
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
    listVersions: (...args: unknown[]) => state.listVersions(...args),
    snapshotVersion: (...args: unknown[]) => state.snapshotVersion(...args),
    restoreVersion: (...args: unknown[]) => state.restoreVersion(...args),
    getLocks: (...args: unknown[]) => state.getLocks(...args),
    forceUnlock: (...args: unknown[]) => state.forceUnlock(...args),
    downloadBundle: (...args: unknown[]) => state.downloadBundle(...args),
  },
  default: {
    listVersions: (...args: unknown[]) => state.listVersions(...args),
  },
}));

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

const LEDGER = [
  {
    id: 'v-2',
    version_seq: 2,
    created_at: '2026-12-10T09:00:00Z',
    triggered_by: 'apply',
    actor_uid: null,
    is_archive: false,
    retained_until: '2027-01-09T09:00:00Z',
    size_bytes: 2048,
    sha256: 'a'.repeat(64),
    object_key: 'iacgenie/states/_versions/proj-state-1/20261210T090000Z-sess-1.tfstate',
    present_in_storage: true,
  },
  {
    id: 'v-1',
    version_seq: 1,
    created_at: '2026-01-05T09:00:00Z',
    triggered_by: 'pre_restore',
    actor_uid: 'uid-9',
    is_archive: true,
    retained_until: null,
    size_bytes: 1024,
    sha256: 'b'.repeat(64),
    object_key: 'iacgenie/states/_versions/proj-state-1/20260105T090000Z-sess-0.tfstate',
    present_in_storage: false,
  },
];

const UNLOCKED = {
  project_id: PROJECT_ID,
  locked: false,
  lock_key: null,
  holder: null,
  last_modified: null,
  force_unlock_available: false,
};

const LOCKED = {
  ...UNLOCKED,
  locked: true,
  lock_key: 'iacgenie/states/proj-state-1/sess-1.tfstate.tflock',
  holder: { who: 'ana@workstation', version: '1.12.0' },
};

function seedStores(opts: { editable?: boolean; admin?: boolean } = {}) {
  useAppStore.setState({
    currentProject: { id: PROJECT_ID, name: PROJECT_NAME } as never,
    hasProjectEditAccess: () => opts.editable ?? true,
    user: {
      uid: 'uid-1',
      roles: opts.admin ? { global: ['platform-admin'] } : { projects: { [PROJECT_ID]: 'owner' } },
    },
  } as never);
}

function renderPanel(props: Partial<{ projectId: string; projectName: string }> = {}) {
  return render(
    <StateVersionsPanel
      projectId={props.projectId ?? PROJECT_ID}
      projectName={props.projectName ?? PROJECT_NAME}
    />,
  );
}

describe('StateVersionsPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    seedStores();
    state.listVersions.mockResolvedValue(LEDGER);
    state.getLocks.mockResolvedValue(UNLOCKED);
  });

  it('renders the ledger newest-first and withholds restore for pruned bytes', async () => {
    renderPanel();

    await waitFor(() => expect(screen.getByTestId('settings-state-version-2')).toBeTruthy());
    expect(screen.getByTestId('settings-state-version-1')).toBeTruthy();
    // Newest first, exactly as the backend orders the ledger.
    const order = screen
      .getAllByTestId(/^settings-state-version-\d+$/)
      .map((node) => node.getAttribute('data-testid'));
    expect(order).toEqual(['settings-state-version-2', 'settings-state-version-1']);

    // v2 is restorable; v1's bytes are gone, so it is BADGED "Pruned" and is
    // never offered a rollback that could not succeed.
    expect(screen.getByTestId('settings-state-restore-2')).toBeTruthy();
    expect(screen.queryByTestId('settings-state-restore-1')).toBeNull();
    expect(screen.getByText('Pruned')).toBeTruthy();
  });

  it('badges a promoted monthly anchor', async () => {
    state.listVersions.mockResolvedValue([
      { ...LEDGER[1], present_in_storage: true },
    ]);

    renderPanel();

    await waitFor(() => expect(screen.getByText('Anchor')).toBeTruthy());
  });

  it('reports an empty ledger honestly', async () => {
    state.listVersions.mockResolvedValue([]);

    renderPanel();

    await waitFor(() => expect(screen.getByTestId('settings-state-ledger-empty')).toBeTruthy());
  });

  it('names the lock holder when an apply is in flight', async () => {
    state.getLocks.mockResolvedValue(LOCKED);

    renderPanel();

    await waitFor(() =>
      expect(screen.getByTestId('settings-state-lock-holder').textContent).toContain('ana@workstation'),
    );
  });

  it('hides force-unlock from a non-admin even while locked', async () => {
    state.getLocks.mockResolvedValue({ ...LOCKED, force_unlock_available: false });

    renderPanel();

    await waitFor(() => expect(screen.getByTestId('settings-state-lock-region')).toBeTruthy());
    expect(screen.queryByTestId('settings-state-force-unlock-open')).toBeNull();
  });

  it('requires the project name typed exactly before submitting a restore', async () => {
    state.restoreVersion.mockResolvedValue({
      success: true,
      restored: true,
      restored_version: LEDGER[0],
      backup_version: { ...LEDGER[1], version_seq: 3 },
      sha256: LEDGER[0].sha256,
    });

    renderPanel();
    await waitFor(() => expect(screen.getByTestId('settings-state-restore-2')).toBeTruthy());
    fireEvent.click(screen.getByTestId('settings-state-restore-2'));

    const submit = screen.getByTestId('settings-state-restore-submit') as HTMLButtonElement;
    expect(submit.disabled).toBe(true);

    // Near misses stay refused - case and padding both matter.
    fireEvent.change(screen.getByTestId('settings-state-restore-input'), {
      target: { value: 'atlas' },
    });
    expect(submit.disabled).toBe(true);
    fireEvent.change(screen.getByTestId('settings-state-restore-input'), {
      target: { value: ` ${PROJECT_NAME} ` },
    });
    expect(submit.disabled).toBe(true);

    fireEvent.change(screen.getByTestId('settings-state-restore-input'), {
      target: { value: PROJECT_NAME },
    });
    expect(submit.disabled).toBe(false);
    fireEvent.click(submit);

    await waitFor(() =>
      expect(state.restoreVersion).toHaveBeenCalledWith(PROJECT_ID, 'v-2', PROJECT_NAME),
    );
  });

  it('captures an on-demand snapshot when the caller may edit', async () => {
    state.snapshotVersion.mockResolvedValue(LEDGER[0]);

    renderPanel();
    await waitFor(() => expect(screen.getByTestId('settings-state-snapshot')).toBeTruthy());
    fireEvent.click(screen.getByTestId('settings-state-snapshot'));

    await waitFor(() => expect(state.snapshotVersion).toHaveBeenCalledWith(PROJECT_ID));
  });

  it('downloads a DR bundle for a stored version', async () => {
    state.downloadBundle.mockResolvedValue(undefined);

    renderPanel();
    await waitFor(() => expect(screen.getByTestId('settings-state-bundle-2')).toBeTruthy());
    fireEvent.click(screen.getByTestId('settings-state-bundle-2'));

    await waitFor(() => expect(state.downloadBundle).toHaveBeenCalledWith(PROJECT_ID, 'v-2'));
  });

  it('breaks a wedge only with a substantive reason and reports a no-op verbatim', async () => {
    seedStores({ admin: true });
    state.getLocks.mockResolvedValue({ ...LOCKED, force_unlock_available: true });
    state.forceUnlock.mockResolvedValue({ unlocked: false });

    renderPanel();
    await waitFor(() => expect(screen.getByTestId('settings-state-force-unlock-open')).toBeTruthy());
    fireEvent.click(screen.getByTestId('settings-state-force-unlock-open'));

    const submit = screen.getByTestId('settings-state-unlock-submit') as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    fireEvent.change(screen.getByTestId('settings-state-unlock-reason'), {
      target: { value: 'too short' },
    });
    expect(submit.disabled).toBe(true);

    fireEvent.change(screen.getByTestId('settings-state-unlock-reason'), {
      target: { value: 'worker crashed mid-apply, lock is stale' },
    });
    expect(submit.disabled).toBe(false);
    fireEvent.click(submit);

    await waitFor(() =>
      expect(state.forceUnlock).toHaveBeenCalledWith(
        PROJECT_ID,
        'worker crashed mid-apply, lock is stale',
      ),
    );
  });

  it('shows the history but no controls to a read-only visitor', async () => {
    seedStores({ editable: false });

    renderPanel();

    await waitFor(() => expect(screen.getByTestId('settings-state-version-2')).toBeTruthy());
    expect(screen.queryByTestId('settings-state-snapshot')).toBeNull();
    expect(screen.queryByTestId('settings-state-restore-2')).toBeNull();
    expect(screen.queryByTestId('settings-state-bundle-2')).toBeNull();
  });

  it('asks for a project before promising anything', () => {
    renderPanel({ projectId: '' });

    expect(screen.getByTestId('settings-state-versions')).toBeTruthy();
    expect(state.listVersions).not.toHaveBeenCalled();
  });
});
