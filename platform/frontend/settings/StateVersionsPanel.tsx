// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Archive, Camera, Download, History, Lock, RefreshCw, Undo2, Unlock } from 'lucide-react';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Modal from '../ui/Modal';
import Badge from '../ui/Badge';
import toast from 'react-hot-toast';
import { useAppStore } from '../store/useAppStore';
import {
  stateService,
  type StateLockStatus,
  type StateVersion,
} from '../services/stateService';
import { errorMessage } from './utils/errorMessage';

/**
 * Settings ▸ State ▸ Backups — EVOLUTION-PLAN F2.3.
 *
 * Four questions an operator asks during an incident, in the order they ask them:
 *
 * 1. WHAT DO I HAVE? The `state_versions` ledger (migration 028): sequence,
 *    trigger, actor, size, SHA-256 and - crucially - `present_in_storage`, so a
 *    snapshot pruned by retention never LOOKS restorable.
 * 2. IS ANYBODY ELSE WRITING? The native lock badge from
 *    `GET /api/state/{id}/locks`. OpenTofu's lock is a real S3 object, so this
 *    is a live read, not a cached opinion.
 * 3. CAN I GO BACK? The restore wizard. It demands the project name TYPE-EXACT
 *    before enabling the button — a courtesy, not the guard: the backend
 *    compares the same string byte for byte and answers
 *    `400 state_restore_confirmation_mismatch` if it drifted. Disabling the
 *    button here saves a round trip; the server check is what makes the action
 *    safe, and this component never pretends otherwise.
 * 4. AM I STUCK? Admins only, and only with a written reason (≥10 characters,
 *    persisted in the audit trail), may a wedged lock be broken.
 *
 * HONESTY RULES (same culture as StateSettingsPanel):
 *  - a version whose bytes are gone is badged "pruned", never offered as a
 *    rollback target;
 *  - force-unlock reports the backend's own `unlocked` flag verbatim, so an
 *    idempotent no-op reads as "nothing was locked" instead of a fake success;
 *  - every status string lives in the DOM (never icon-only) and the status
 *    region is `aria-live="polite"`.
 */

interface StateVersionsPanelProps {
  projectId: string;
  /** Shown in the restore wizard so the operator knows what to type. */
  projectName?: string;
}

/** Human date for a ledger row (falls back to the raw string when unparsable). */
const formatStamp = (value?: string | null): string => {
  if (!value) return '—';
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return String(value);
  return parsed.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
};

const formatBytes = (value: number): string => {
  if (!Number.isFinite(value) || value <= 0) return '0 B';
  const units = ['B', 'KB', 'MB'];
  let scaled = value;
  let unit = 0;
  while (scaled >= 1024 && unit < units.length - 1) {
    scaled /= 1024;
    unit += 1;
  }
  return `${scaled.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
};

const TRIGGER_LABEL: Record<string, string> = {
  apply: 'apply',
  manual: 'manual',
  pre_restore: 'pre-restore backup',
};

const StateVersionsPanel: React.FC<StateVersionsPanelProps> = ({ projectId, projectName }) => {
  const hasProjectEditAccess = useAppStore((state) => state.hasProjectEditAccess);
  const isAdmin = useAppStore((state) => {
    const roles = (state.user as { roles?: Record<string, unknown> } | undefined)?.roles;
    return Boolean(roles && Object.prototype.hasOwnProperty.call(roles, 'global'));
  });
  const canEdit = Boolean(projectId) && hasProjectEditAccess(projectId);

  const [versions, setVersions] = useState<StateVersion[]>([]);
  const [locks, setLocks] = useState<StateLockStatus | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState<'snapshot' | 'restore' | 'unlock' | 'bundle' | null>(null);
  const [restoreTarget, setRestoreTarget] = useState<StateVersion | null>(null);
  const [confirmation, setConfirmation] = useState('');
  const [unlockOpen, setUnlockOpen] = useState(false);
  const [reason, setReason] = useState('');

  const expectedName = projectName || projectId;
  const confirmationMatches = confirmation.trim().length > 0 && confirmation === expectedName;
  const reasonValid = reason.trim().length >= 10;

  const load = useCallback(async () => {
    if (!projectId) return;
    setLoading(true);
    try {
      // Independent reads: a project without remote state simply has no ledger,
      // and that must not hide the lock answer (or vice versa).
      const [ledger, lockStatus] = await Promise.all([
        stateService.listVersions(projectId).catch(() => [] as StateVersion[]),
        stateService.getLocks(projectId).catch(() => null as StateLockStatus | null),
      ]);
      setVersions(ledger);
      setLocks(lockStatus);
    } finally {
      setLoading(false);
    }
  }, [projectId]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleSnapshot = async () => {
    if (!projectId) return;
    setBusy('snapshot');
    try {
      await stateService.snapshotVersion(projectId);
      toast.success('State snapshot captured.');
      await load();
    } catch (error) {
      toast.error(errorMessage(error, 'Could not snapshot the state.'));
    } finally {
      setBusy(null);
    }
  };

  const handleRestore = async () => {
    if (!projectId || !restoreTarget) return;
    setBusy('restore');
    try {
      const result = await stateService.restoreVersion(
        projectId,
        restoreTarget.id,
        confirmation,
      );
      const backup = result?.backup_version?.version_seq;
      toast.success(
        backup
          ? `Rolled back to v${restoreTarget.version_seq}. Safety-net backup v${backup} captured.`
          : `Rolled back to v${restoreTarget.version_seq}.`,
      );
      setRestoreTarget(null);
      setConfirmation('');
      await load();
    } catch (error) {
      toast.error(errorMessage(error, 'Could not restore that version.'));
    } finally {
      setBusy(null);
    }
  };

  const handleUnlock = async () => {
    if (!projectId) return;
    setBusy('unlock');
    try {
      const result = await stateService.forceUnlock(projectId, reason.trim());
      toast.success(
        result?.unlocked
          ? 'Lock released.'
          : 'Nothing was locked — the project is already free.',
      );
      setUnlockOpen(false);
      setReason('');
      await load();
    } catch (error) {
      toast.error(errorMessage(error, 'Could not release the lock.'));
    } finally {
      setBusy(null);
    }
  };

  const handleBundle = async (version: StateVersion) => {
    if (!projectId) return;
    setBusy('bundle');
    try {
      await stateService.downloadBundle(projectId, version.id);
      toast.success(`Downloaded v${version.version_seq} bundle.`);
    } catch (error) {
      toast.error(errorMessage(error, 'Could not download the bundle.'));
    } finally {
      setBusy(null);
    }
  };

  const holderLabel = useMemo(() => {
    const who = locks?.holder?.who;
    return who ? String(who) : 'unknown holder';
  }, [locks]);

  if (!projectId) {
    return (
      <Card variant="empty-state" data-testid="settings-state-versions">
        <p className="text-sm text-slate-500 dark:text-slate-400">
          Select a project to inspect its state backups.
        </p>
      </Card>
    );
  }

  return (
    <div className="space-y-6" data-testid="settings-state-versions">
      <Card className="border-slate-200 dark:border-slate-700" data-testid="settings-state-versions-card">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">
              State backups
            </h2>
            <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
              Every apply leaves a hashed snapshot. Old ones prune themselves
              (30 days daily, twelve monthly anchors).
            </p>
          </div>
          <Button
            variant="ghost"
            size="sm"
            isLoading={loading}
            data-testid="settings-state-versions-refresh"
            onClick={() => void load()}
          >
            <RefreshCw className="w-4 h-4 mr-2" />
            Refresh
          </Button>
        </div>

        <div
          className="mt-4 flex flex-wrap items-center gap-2"
          aria-live="polite"
          data-testid="settings-state-lock-region"
        >
          {locks?.locked ? (
            <>
              <Badge variant="warning">
                <Lock className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
                Locked · {holderLabel}
              </Badge>
              <span className="text-xs text-slate-500 dark:text-slate-400" data-testid="settings-state-lock-holder">
                {holderLabel}
              </span>
              {isAdmin && locks.force_unlock_available ? (
                <Button
                  variant="danger"
                  size="sm"
                  data-testid="settings-state-force-unlock-open"
                  onClick={() => setUnlockOpen(true)}
                >
                  <Unlock className="w-4 h-4 mr-2" />
                  Force unlock
                </Button>
              ) : null}
            </>
          ) : (
            <Badge variant="success">
              <Unlock className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
              Unlocked
            </Badge>
          )}
        </div>

        {canEdit ? (
          <div className="mt-4">
            <Button
              variant="secondary"
              size="sm"
              isLoading={busy === 'snapshot'}
              data-testid="settings-state-snapshot"
              onClick={() => void handleSnapshot()}
            >
              <Camera className="w-4 h-4 mr-2" />
              Snapshot now
            </Button>
          </div>
        ) : null}
      </Card>

      <Card className="border-slate-200 dark:border-slate-700" data-testid="settings-state-ledger-card">
        <h3 className="text-base font-semibold text-slate-900 dark:text-slate-50">
          Version ledger
        </h3>
        {versions.length === 0 ? (
          <p className="mt-3 text-sm text-slate-500 dark:text-slate-400" data-testid="settings-state-ledger-empty">
            No snapshots yet. The next successful apply records one.
          </p>
        ) : (
          <ul className="mt-3 divide-y divide-slate-200 dark:divide-slate-700">
            {versions.map((version) => (
              <li
                key={version.id}
                className="flex flex-wrap items-center justify-between gap-3 py-3"
                data-testid={`settings-state-version-${version.version_seq}`}
              >
                <div className="min-w-0">
                  <p className="text-sm font-medium text-slate-900 dark:text-slate-50">
                    v{version.version_seq} ·{' '}
                    {TRIGGER_LABEL[version.triggered_by] || version.triggered_by}
                    <span className="ml-2 text-xs text-slate-500 dark:text-slate-400">
                      {formatStamp(version.created_at)}
                    </span>
                  </p>
                  <p className="mt-1 truncate text-xs text-slate-500 dark:text-slate-400">
                    {formatBytes(version.size_bytes)} · sha256 {version.sha256.slice(0, 12)}…
                    {version.actor_uid ? ` · ${version.actor_uid}` : ''}
                  </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {version.is_archive ? (
                    <Badge variant="info">
                      <Archive className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
                      Anchor
                    </Badge>
                  ) : null}
                  {!version.present_in_storage ? (
                    <Badge variant="neutral">Pruned</Badge>
                  ) : null}
                  {canEdit && version.present_in_storage ? (
                    <>
                      <Button
                        variant="outline"
                        size="sm"
                        data-testid={`settings-state-restore-${version.version_seq}`}
                        onClick={() => {
                          setRestoreTarget(version);
                          setConfirmation('');
                        }}
                      >
                        <Undo2 className="w-4 h-4 mr-2" />
                        Restore
                      </Button>
                      <Button
                        variant="ghost"
                        size="sm"
                        isLoading={busy === 'bundle'}
                        data-testid={`settings-state-bundle-${version.version_seq}`}
                        onClick={() => void handleBundle(version)}
                      >
                        <Download className="w-4 h-4 mr-2" />
                        Bundle
                      </Button>
                    </>
                  ) : null}
                </div>
              </li>
            ))}
          </ul>
        )}
      </Card>

      <Modal
        isOpen={Boolean(restoreTarget)}
        onClose={() => {
          if (busy !== 'restore') setRestoreTarget(null);
        }}
        title={`Restore v${restoreTarget?.version_seq ?? ''}`}
        subtitle="This replaces the live state. A pre-restore backup is captured first."
        size="md"
      >
        <div className="space-y-4" data-testid="settings-state-restore-dialog">
          <dl className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-sm">
            <dt className="text-slate-500 dark:text-slate-400">Captured</dt>
            <dd>{formatStamp(restoreTarget?.created_at)}</dd>
            <dt className="text-slate-500 dark:text-slate-400">Trigger</dt>
            <dd>{restoreTarget ? TRIGGER_LABEL[restoreTarget.triggered_by] || restoreTarget.triggered_by : ''}</dd>
            <dt className="text-slate-500 dark:text-slate-400">SHA-256</dt>
            <dd className="truncate">{restoreTarget?.sha256.slice(0, 16)}…</dd>
          </dl>
          <label className="block text-sm" htmlFor="state-restore-confirm">
            Type <span className="font-semibold" data-testid="settings-state-restore-target-name">{expectedName}</span> to confirm:
            <input
              id="state-restore-confirm"
              value={confirmation}
              onChange={(event) => setConfirmation(event.target.value)}
              autoComplete="off"
              className="mt-2 min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm dark:border-slate-600 dark:bg-slate-900"
              data-testid="settings-state-restore-input"
            />
          </label>
          <p className="text-xs text-slate-500 dark:text-slate-400" data-testid="settings-state-restore-help">
            The server re-checks this string byte for byte; a near-miss is refused.
          </p>
          <div className="flex justify-end gap-2">
            <Button variant="ghost" size="sm" onClick={() => setRestoreTarget(null)}>
              Cancel
            </Button>
            <Button
              variant="danger"
              size="sm"
              isLoading={busy === 'restore'}
              disabled={!confirmationMatches}
              data-testid="settings-state-restore-submit"
              onClick={() => void handleRestore()}
            >
              <History className="w-4 h-4 mr-2" />
              Restore this version
            </Button>
          </div>
        </div>
      </Modal>

      <Modal
        isOpen={unlockOpen}
        onClose={() => {
          if (busy !== 'unlock') setUnlockOpen(false);
        }}
        title="Break the state lock"
        subtitle="Only do this when you are certain no apply is running."
        size="md"
      >
        <div className="space-y-4" data-testid="settings-state-unlock-dialog">
          <p className="text-sm text-slate-600 dark:text-slate-300">
            Held by <span className="font-medium">{holderLabel}</span>. Breaking a
            lock lets a second apply proceed while the first may still be running.
          </p>
          <label className="block text-sm" htmlFor="state-unlock-reason">
            Reason (minimum 10 characters, recorded in the audit trail):
            <textarea
              id="state-unlock-reason"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              rows={3}
              className="mt-2 min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm dark:border-slate-600 dark:bg-slate-900"
              data-testid="settings-state-unlock-reason"
            />
          </label>
          <div className="flex justify-end gap-2">
            <Button variant="ghost" size="sm" onClick={() => setUnlockOpen(false)}>
              Cancel
            </Button>
            <Button
              variant="danger"
              size="sm"
              isLoading={busy === 'unlock'}
              disabled={!reasonValid}
              data-testid="settings-state-unlock-submit"
              onClick={() => void handleUnlock()}
            >
              Release the lock
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
};

export default StateVersionsPanel;
