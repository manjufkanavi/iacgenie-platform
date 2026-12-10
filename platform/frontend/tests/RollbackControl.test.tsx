// SPDX-License-Identifier: MPL-2.0
/**
 * F7.9 — RollbackControl: the operator-facing half of "go back to before the apply".
 *
 * The service is a hoisted double (no fetch, no network), so every assertion is
 * about what an OPERATOR can observe:
 *
 *   1. the trigger exists, and opening the sheet reads the session's rollback
 *      points (with an honest "Loading rollback points…" while in flight);
 *   2. only genuinely restorable points are offered — `pre_restore` backups,
 *      state-less first-apply snapshots and already-consumed rows are filtered
 *      out, the newest survivor is pre-selected, and a session with NONE is told
 *      the truth instead of being handed a dead button;
 *   3. confirming posts the SELECTED artifact id, toasts, reports upward and
 *      closes;
 *   4. backing out never mutates anything;
 *   5. a refusal (here the 503 safety-net gate) reaches the screen as the
 *      SERVER'S OWN sentence, with a Retry.
 *
 * Queries are role/label/text based on purpose — no class-name coupling.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import RollbackControl from '../ui/RollbackControl';
import type { RollbackArtifact, RollbackResult } from '../services/rollbackService';

const SID = 'sess-f79-demo';

const svc = vi.hoisted(() => ({ list: vi.fn(), rollback: vi.fn() }));
const toastMock = vi.hoisted(() => ({
  success: vi.fn(() => ''),
  error: vi.fn(() => ''),
}));

vi.mock('../services/rollbackService', () => ({
  __esModule: true,
  listRollbackArtifacts: (...args: unknown[]) => svc.list(...args),
  rollbackTofuSession: (...args: unknown[]) => svc.rollback(...args),
  default: {
    listRollbackArtifacts: (...args: unknown[]) => svc.list(...args),
    rollbackTofuSession: (...args: unknown[]) => svc.rollback(...args),
  },
}));

vi.mock('react-hot-toast', () => ({ __esModule: true, default: toastMock }));

// ---------------------------------------------------------------------------
// Fixtures (field-for-field the GET /rollback-artifacts row shape)
// ---------------------------------------------------------------------------

const artifact = (overrides: Partial<RollbackArtifact>): RollbackArtifact => ({
  id: 'art-default',
  project_id: 'proj-f79',
  session_id: SID,
  artifact_seq: 1,
  purpose: 'pre_apply',
  storage: 'minio',
  locator: 'rollbacks/proj-f79/20261210T090000Z',
  state_present: true,
  state_sha256: 'a'.repeat(64),
  state_size_bytes: 2048,
  code_sha256: 'b'.repeat(64),
  code_size_bytes: 4096,
  code_file_count: 3,
  plan_present: true,
  plan_sha256: 'c'.repeat(64),
  approved_plan_sha256: null,
  apply_run_id: null,
  actor_uid: 'uid-operator',
  rolled_back_at: null,
  created_at: '2026-12-10T09:00:00Z',
  ...overrides,
});

/** Newest first, exactly as the server orders it. */
const NEWEST = artifact({
  id: 'art-3',
  artifact_seq: 3,
  code_file_count: 4,
  state_size_bytes: 3072,
  created_at: '2026-12-10T11:30:00Z',
});
const OLDER_USABLE = artifact({
  id: 'art-1',
  artifact_seq: 1,
  code_file_count: 2,
  created_at: '2026-12-09T08:15:00Z',
});
const PRE_RESTORE_BACKUP = artifact({
  id: 'art-2',
  artifact_seq: 2,
  purpose: 'pre_restore',
  created_at: '2026-12-10T10:00:00Z',
});
const NO_STATE_SNAPSHOT = artifact({
  id: 'art-0',
  artifact_seq: 0,
  state_present: false,
  state_sha256: null,
  state_size_bytes: null,
  created_at: '2026-12-08T07:00:00Z',
});
const ALREADY_CONSUMED = artifact({
  id: 'art-minus',
  artifact_seq: -1,
  rolled_back_at: '2026-12-10T12:00:00Z',
  created_at: '2026-12-07T06:00:00Z',
});

const RESULT: RollbackResult = {
  session_id: SID,
  rolled_back: true,
  artifact: NEWEST,
  safety_backup: { artifact_id: 'art-pre-restore' },
  state: { target: 'minio', sha256_verified: true, size_bytes: 3072 },
  code: { restored: ['main.tf'], skipped: [], wiped: 2 },
  approval_revoked: true,
  notice: 'State and code restored. Re-run plan and approve before the next apply.',
};

/** Stand-in for `RollbackError`: message carries the server's own words. */
const httpError = (message: string, status: number, detail: unknown): Error =>
  Object.assign(new Error(message), { name: 'RollbackError', status, detail });

const GATE_REASON =
  'safety backup failed, NOTHING was changed: minio unreachable from worker';
/** Regex flavour: the sentence rides inside the service's composed message. */
const GATE_REASON_MATCHER = /safety backup failed, NOTHING was changed: minio unreachable from worker/;

/** Render + open, so every scenario starts from the same observable state. */
const openDialog = async (options: { onRolledBack?: (result: RollbackResult) => void } = {}) => {
  render(<RollbackControl sessionId={SID} onRolledBack={options.onRolledBack} />);
  fireEvent.click(screen.getByRole('button', { name: /Rollback…/ }));
  return screen.findByRole('dialog');
};

beforeEach(() => {
  vi.clearAllMocks();
  svc.list.mockResolvedValue([NEWEST, OLDER_USABLE]);
  svc.rollback.mockResolvedValue(RESULT);
});

describe('RollbackControl — trigger + list', () => {
  it('offers a Rollback… trigger that opens the dialog and reads the session', async () => {
    const { container } = render(<RollbackControl sessionId={SID} />);

    const trigger = screen.getByRole('button', { name: /Rollback…/ });
    expect(trigger).toHaveAttribute('title', 'Restore state + code from a pre-apply snapshot');
    // Nothing is read (or mutated) before the operator asks.
    expect(svc.list).not.toHaveBeenCalled();
    expect(container.querySelector('[role="dialog"]')).toBeNull();

    fireEvent.click(trigger);
    const dialog = await screen.findByRole('dialog');
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    await waitFor(() => expect(svc.list).toHaveBeenCalledWith(SID));
    expect(svc.rollback).not.toHaveBeenCalled();
  });

  it('says "Loading rollback points…" while the list is in flight', async () => {
    let release: ((rows: RollbackArtifact[]) => void) | null = null;
    svc.list.mockImplementationOnce(
      () =>
        new Promise<RollbackArtifact[]>((resolve) => {
          release = resolve;
        })
    );
    render(<RollbackControl sessionId={SID} />);
    fireEvent.click(screen.getByRole('button', { name: /Rollback…/ }));

    expect(await screen.findByText('Loading rollback points…')).toBeInTheDocument();

    await act(async () => {
      release?.([NEWEST]);
    });
    expect(await screen.findAllByRole('radio')).toHaveLength(1);
  });

  it('stays disabled without a session id', () => {
    render(<RollbackControl sessionId="" />);
    expect(screen.getByRole('button', { name: /Rollback…/ })).toBeDisabled();
  });
});

describe('RollbackControl — choosing a point', () => {
  it('lists only restorable pre_apply points, newest pre-selected', async () => {
    svc.list.mockResolvedValue([
      NEWEST,
      PRE_RESTORE_BACKUP,
      NO_STATE_SNAPSHOT,
      ALREADY_CONSUMED,
      OLDER_USABLE,
    ]);
    const dialog = await openDialog();

    await waitFor(() => expect(within(dialog).getAllByRole('radio')).toHaveLength(2));

    // Filtered out: the pre_restore backup, the state-less snapshot, the consumed row.
    expect(within(dialog).queryByText(/pre_restore/i)).not.toBeInTheDocument();
    expect(within(dialog).queryByDisplayValue('art-2')).not.toBeInTheDocument();
    expect(within(dialog).queryByDisplayValue('art-0')).not.toBeInTheDocument();
    expect(within(dialog).queryByDisplayValue('art-minus')).not.toBeInTheDocument();

    // Each surviving row states seq · local time · code-file count · state size.
    const newestRadio = within(dialog).getByDisplayValue('art-3') as HTMLInputElement;
    expect(newestRadio.checked).toBe(true); // newest = default selection
    expect(newestRadio.closest('label')).toHaveTextContent('#3');
    expect(newestRadio.closest('label')).toHaveTextContent('4 code file(s)');
    expect(newestRadio.closest('label')).toHaveTextContent('3.0 KiB state');

    const olderRadio = within(dialog).getByDisplayValue('art-1') as HTMLInputElement;
    expect(olderRadio.checked).toBe(false);
    expect(olderRadio.closest('label')).toHaveTextContent('#1');
    expect(olderRadio.closest('label')).toHaveTextContent('2 code file(s)');

    // The consequence is spelled out whether or not a point exists.
    expect(within(dialog).getByText(/Infrastructure already changed is NOT reverted automatically/))
      .toBeInTheDocument();
  });

  it('reports the honest empty state and blocks the confirm when nothing is restorable', async () => {
    svc.list.mockResolvedValue([PRE_RESTORE_BACKUP, ALREADY_CONSUMED]);
    const dialog = await openDialog();

    expect(
      await within(dialog).findByText(
        'No rollback points yet — one is captured automatically before every approved apply.'
      )
    ).toBeInTheDocument();
    expect(within(dialog).queryAllByRole('radio')).toHaveLength(0);
    expect(screen.getByTestId('rollback-confirm-button')).toBeDisabled();
  });

  it('surfaces the server message verbatim (plus Retry) when the list read fails', async () => {
    svc.list.mockRejectedValueOnce(httpError(
      `Rollback point listing failed (HTTP 503): ${GATE_REASON}`,
      503,
      { gate: 'rollback_artifact', reason: GATE_REASON }
    ));
    const dialog = await openDialog();

    expect(await within(dialog).findByText(GATE_REASON_MATCHER)).toBeInTheDocument();

    const retry = within(dialog).getByRole('button', { name: /retry/i });
    svc.list.mockResolvedValueOnce([NEWEST]);
    fireEvent.click(retry);
    await waitFor(() => expect(svc.list).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(within(dialog).getAllByRole('radio')).toHaveLength(1));
  });
});

describe('RollbackControl — committing', () => {
  it('posts the selected artifact, toasts, reports upward and closes', async () => {
    const onRolledBack = vi.fn();
    const dialog = await openDialog({ onRolledBack });
    await waitFor(() => expect(within(dialog).getAllByRole('radio')).toHaveLength(2));

    // Pick the OLDER point on purpose — the selection must travel, not assume.
    fireEvent.click(within(dialog).getByDisplayValue('art-1'));
    fireEvent.click(screen.getByTestId('rollback-confirm-button'));

    await waitFor(() =>
      expect(svc.rollback).toHaveBeenCalledWith(SID, { artifactId: 'art-1' })
    );
    await waitFor(() => expect(toastMock.success).toHaveBeenCalledTimes(1));
    expect(onRolledBack).toHaveBeenCalledTimes(1);
    expect(onRolledBack.mock.calls[0][0]).toEqual(RESULT);
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('never mutates when the operator backs out (cancel, Escape or backdrop)', async () => {
    render(<RollbackControl sessionId={SID} />);
    const trigger = screen.getByRole('button', { name: /Rollback…/ });

    // Cancel.
    fireEvent.click(trigger);
    let dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(within(dialog).getAllByRole('radio')).toHaveLength(2));
    fireEvent.click(within(dialog).getByRole('button', { name: /^cancel$/i }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());

    // Escape.
    fireEvent.click(trigger);
    dialog = await screen.findByRole('dialog');
    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());

    // Backdrop click.
    fireEvent.click(trigger);
    dialog = await screen.findByRole('dialog');
    fireEvent.click(screen.getByTestId('rollback-control-dialog'));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());

    expect(svc.rollback).not.toHaveBeenCalled();
    expect(toastMock.success).not.toHaveBeenCalled();
  });

  it('keeps the dialog open and shows the refusal when the rollback is refused', async () => {
    svc.rollback.mockRejectedValueOnce(
      httpError(`Rollback failed (HTTP 503): ${GATE_REASON}`, 503, {
        gate: 'rollback_artifact',
        reason: GATE_REASON,
      })
    );
    const dialog = await openDialog();
    await waitFor(() => expect(within(dialog).getAllByRole('radio')).toHaveLength(2));

    fireEvent.click(screen.getByTestId('rollback-confirm-button'));

    expect((await within(dialog).findAllByText(GATE_REASON_MATCHER)).length).toBeGreaterThan(0);
    expect(toastMock.error).toHaveBeenCalledTimes(1);
    // Stayed open: nothing was lost, the operator can correct course.
    expect(screen.queryByRole('dialog')).toBeInTheDocument();
    expect(screen.getByTestId('rollback-confirm-button')).toBeEnabled();
    expect(svc.list).toHaveBeenCalledTimes(1);
  });
});
