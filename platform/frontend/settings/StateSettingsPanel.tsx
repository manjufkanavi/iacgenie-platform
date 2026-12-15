// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Database, KeyRound, Lock, RefreshCw, RotateCcw, ShieldAlert } from 'lucide-react';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Modal from '../ui/Modal';
import Badge from '../ui/Badge';
import EncryptionTrustBanner from '../ui/EncryptionTrustBanner';
import toast from 'react-hot-toast';
import { useAppStore } from '../store/useAppStore';
import {
  stateService,
  type EncryptionDescription,
  type StateBackend,
} from '../services/stateService';
// F2.3: the version ledger, restore wizard and lock controls live in their own
// component (they own modals and busy-state of their own) and are mounted here
// as the fourth layer of the same story: where state lives, whether it is
// sealed, what can be acted on - and what history exists to roll back to.
import StateVersionsPanel from './StateVersionsPanel';
import { errorMessage } from './utils/errorMessage';

/**
 * Settings ▸ State & Encryption — EVOLUTION-PLAN F2.2.
 *
 * One question, answered in three layers, in the order an operator asks it:
 *
 * 1. WHERE DOES STATE LIVE? Remote (MinIO, versioned) or local — the F2.1
 *    answer, read straight from `GET /api/state/backends`.
 * 2. IS IT SEALED? Per-project encryption badge, fed by
 *    `GET /api/state/backends/<id>/encryption`, which carries a LIVE OpenBao
 *    probe rather than a cached guess.
 * 3. CAN I ACT? Provision (admin-flavoured), toggle, rotate.
 *
 * HONESTY RULES (the whole point of this panel):
 *  - "Encrypted via OpenBao" is claimed ONLY when the backend says the key
 *    exists AND OpenBao answered; an unreachable KEK renders as a WARNING, not
 *    as silence and never as success;
 *  - a provisioned-but-unencrypted project says "Plaintext state" plainly;
 *  - rotation opens a confirmation sheet, because although it invalidates
 *    nothing it is operationally significant (it changes what protects FUTURE
 *    writes and starts a compliance conversation);
 *  - badge text lives in the DOM (never icon-only) and the status region is
 *    `aria-live="polite"`, matching the audit-fix accessibility culture.
 */

interface StateSettingsPanelProps {
  projectId: string;
}

/** Compact, human date for the "rotated …" clause ("" when never rotated). */
const formatDate = (value?: string | null): string => {
  if (!value) return '';
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return String(value);
  return parsed.toLocaleDateString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  });
};

type StatusKind = 'encrypted' | 'plaintext' | 'unreachable' | 'unknown';

interface RowStatus {
  kind: StatusKind;
  /** Text carried in the DOM so screen readers and screenshots agree. */
  label: string;
  detail: string;
}

/** Derive the badge from the LIVE description - never from optimism. */
const describeStatus = (row: EncryptionDescription | null): RowStatus => {
  if (!row) {
    return {
      kind: 'unknown',
      label: 'Not provisioned',
      detail: 'No KEK recorded for this project yet.',
    };
  }
  if (!row.enabled) {
    return {
      kind: 'plaintext',
      label: 'Encryption off',
      detail: 'State is stored in plaintext for new stages.',
    };
  }
  if (!row.openbao_reachable) {
    return {
      kind: 'unreachable',
      label: 'KEK unreachable',
      detail: 'OpenBao did not answer - encryption could not be verified.',
    };
  }
  if (!row.key_exists) {
    return {
      kind: 'unreachable',
      label: 'KEK missing',
      detail: `Transit key ${row.key_name} does not exist yet - stages will fail until it is provisioned.`,
    };
  }
  return {
    kind: 'encrypted',
    label: `Encrypted via OpenBao · KEK v${row.latest_key_version}`,
    detail: row.rotated_at
      ? `Rotated ${formatDate(row.rotated_at)}`
      : `AES-${row.key_length * 8}-GCM via ${row.transit_mount}`,
  };
};

const STATUS_BADGE_VARIANT: Record<StatusKind, 'success' | 'warning' | 'neutral'> = {
  encrypted: 'success',
  plaintext: 'warning',
  unreachable: 'warning',
  unknown: 'neutral',
};

const StateSettingsPanel: React.FC<StateSettingsPanelProps> = ({ projectId }) => {
  const currentProject = useAppStore((state) => state.currentProject);
  const hasProjectEditAccess = useAppStore((state) => state.hasProjectEditAccess);
  const isAdmin = useAppStore((state) => {
    const roles = (state.user as { roles?: Record<string, unknown> } | undefined)?.roles;
    return Boolean(roles && Object.prototype.hasOwnProperty.call(roles, 'global'));
  });
  const canEdit = Boolean(projectId) && hasProjectEditAccess(projectId);
  const projectName = (currentProject as { name?: string } | null)?.name || projectId;

  const [backends, setBackends] = useState<StateBackend[]>([]);
  const [encryption, setEncryption] = useState<EncryptionDescription | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyAction, setBusyAction] = useState<'provision' | 'toggle' | 'rotate' | null>(null);
  const [confirmRotate, setConfirmRotate] = useState(false);

  const status = useMemo(() => describeStatus(encryption), [encryption]);
  const backend = useMemo(
    () => backends.find((row) => row.project_id === projectId) || null,
    [backends, projectId],
  );

  const load = useCallback(async () => {
    if (!projectId) return;
    setLoading(true);
    try {
      // Both reads are independent; a missing encryption row is NORMAL (the
      // project was never provisioned) and must not mask the backend list.
      const [backendRows, encryptionRow] = await Promise.all([
        stateService.listBackends().catch(() => [] as StateBackend[]),
        stateService
          .getEncryption(projectId)
          .catch(() => null as EncryptionDescription | null),
      ]);
      setBackends(backendRows);
      setEncryption(encryptionRow);
    } finally {
      setLoading(false);
    }
  }, [projectId]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleProvision = async () => {
    if (!projectId) {
      toast.error('Select a project first.');
      return;
    }
    setBusyAction('provision');
    try {
      await stateService.provisionEncryption([projectId]);
      toast.success(isAdmin ? 'Encryption provisioned.' : 'Encryption provisioned for this project.');
      await load();
    } catch (error) {
      toast.error(errorMessage(error, 'Could not provision encryption.'));
    } finally {
      setBusyAction(null);
    }
  };

  const handleToggle = async (enabled: boolean) => {
    if (!projectId) return;
    setBusyAction('toggle');
    try {
      const refreshed = await stateService.toggleEncryption(projectId, { enabled });
      setEncryption(refreshed);
      toast.success(enabled ? 'State encryption enabled.' : 'State encryption disabled.');
    } catch (error) {
      toast.error(errorMessage(error, 'Could not update the encryption setting.'));
    } finally {
      setBusyAction(null);
    }
  };

  const handleRotate = async () => {
    if (!projectId) return;
    setBusyAction('rotate');
    try {
      const refreshed = await stateService.rotateKey(projectId);
      setEncryption(refreshed);
      setConfirmRotate(false);
      toast.success(`Key rotated to v${refreshed.latest_key_version}.`);
    } catch (error) {
      toast.error(errorMessage(error, 'Could not rotate the key.'));
    } finally {
      setBusyAction(null);
    }
  };

  if (!projectId) {
    return (
      <Card variant="empty-state" data-testid="settings-state-panel">
        <p className="text-sm text-slate-500 dark:text-slate-400">
          Select a project to inspect its state backend and encryption.
        </p>
      </Card>
    );
  }

  return (
    <div className="space-y-6" data-testid="settings-state-panel">
      {/* 1. Where the state lives ------------------------------------------ */}
      <Card className="border-slate-200 dark:border-slate-700" data-testid="settings-state-backend-card">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">
              Remote state
            </h2>
            <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
              Where <span className="font-medium">{projectName}</span>&apos;s OpenTofu
              state is stored.
            </p>
          </div>
          <Button
            variant="ghost"
            size="sm"
            isLoading={loading}
            data-testid="settings-state-refresh"
            onClick={() => void load()}
          >
            <RefreshCw className="w-4 h-4 mr-2" />
            Refresh
          </Button>
        </div>

        <div className="mt-4 flex flex-wrap items-center gap-2" aria-live="polite" data-testid="settings-state-status-region">
          {backend?.enabled ? (
            <>
              <Badge variant={backend.versioning ? 'success' : 'warning'}>
                <Database className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
                {backend.versioning ? 'Remote · versioned' : 'Remote · unversioned'}
              </Badge>
              <span className="text-xs text-slate-500 dark:text-slate-400 break-all min-w-0" data-testid="settings-state-location">
                s3://{backend.bucket}/{backend.key_prefix}
              </span>
            </>
          ) : (
            <Badge variant="neutral">
              <Database className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
              Local sandbox state
            </Badge>
          )}
        </div>
      </Card>

      {/* 2. Is it sealed? --------------------------------------------------- */}
      <Card className="border-slate-200 dark:border-slate-700" data-testid="settings-state-encryption-card">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">
              State encryption
            </h2>
            <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
              Per-project keys in OpenBao&apos;s transit engine seal state and plans
              before they reach the bucket.
            </p>
          </div>
          {/* Carrier span, not a Badge prop: ui/Badge forwards only
              children/variant/className, and the badge TEXT must stay in the DOM
              (screen-reader + screenshot agreement, audit-fix culture). */}
          <span data-testid="settings-state-badge">
            <Badge variant={STATUS_BADGE_VARIANT[status.kind]}>
              <Lock className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
              {status.label}
            </Badge>
          </span>
        </div>

        <div className="mt-4" aria-live="polite">
          {status.kind === 'encrypted' ? (
            <EncryptionTrustBanner
              variant="success"
              message={`Encrypted via OpenBao · KEK v${encryption?.latest_key_version}`}
              secondaryMessage={`${status.detail} · key ${encryption?.key_name}`}
            />
          ) : status.kind === 'unreachable' ? (
            <EncryptionTrustBanner
              variant="warning"
              message={status.label}
              secondaryMessage={status.detail}
            />
          ) : status.kind === 'plaintext' ? (
            <EncryptionTrustBanner
              variant="warning"
              message="Plaintext state"
              secondaryMessage={status.detail}
            />
          ) : (
            <EncryptionTrustBanner
              variant="info"
              message="Not provisioned"
              secondaryMessage="Provision a key to encrypt this project's state and plans."
            />
          )}
        </div>

        {encryption && (
          <dl
            className="mt-4 grid grid-cols-1 sm:grid-cols-2 gap-3 text-sm"
            data-testid="settings-state-details"
          >
            <div>
              <dt className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">Key</dt>
              <dd className="font-mono text-xs" data-testid="settings-state-key-name">
                {encryption.key_name}
              </dd>
            </div>
            <div>
              <dt className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">Algorithm</dt>
              <dd className="text-xs">
                {encryption.algorithm} · AES-{encryption.key_length * 8} ·{' '}
                {encryption.enforced ? 'enforced' : 'not enforced'}
              </dd>
            </div>
            <div>
              <dt className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">KeK version</dt>
              <dd className="text-xs" data-testid="settings-state-key-version">
                v{encryption.latest_key_version}
                {encryption.rotated_at ? ` · rotated ${formatDate(encryption.rotated_at)}` : ''}
              </dd>
            </div>
            <div>
              <dt className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">OpenBao</dt>
              <dd className="text-xs" data-testid="settings-state-openbao-probe">
                {encryption.openbao_reachable
                  ? encryption.key_exists
                    ? 'reachable · key present'
                    : 'reachable · key MISSING'
                  : 'unreachable — encryption unverified'}
              </dd>
            </div>
          </dl>
        )}

        <div className="mt-5 flex flex-wrap gap-2">
          <Button
            variant="secondary"
            size="sm"
            isLoading={busyAction === 'provision'}
            disabled={!canEdit}
            data-testid="settings-state-provision"
            onClick={() => void handleProvision()}
          >
            <KeyRound className="w-4 h-4 mr-2" />
            Provision encryption
          </Button>
          <Button
            variant="secondary"
            size="sm"
            isLoading={busyAction === 'toggle'}
            disabled={!canEdit || !encryption}
            data-testid="settings-state-toggle"
            onClick={() => void handleToggle(!encryption?.enabled)}
          >
            <ShieldAlert className="w-4 h-4 mr-2" />
            {encryption?.enabled ? 'Disable encryption' : 'Enable encryption'}
          </Button>
          <Button
            variant="outline"
            size="sm"
            disabled={!canEdit || !encryption}
            data-testid="settings-state-rotate"
            onClick={() => setConfirmRotate(true)}
          >
            <RotateCcw className="w-4 h-4 mr-2" />
            Rotate KEK
          </Button>
        </div>
        {!isAdmin && (
          <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
            Provisioning EVERY project (not just this one) requires an administrator.
          </p>
        )}
      </Card>

      {/* 3. What history exists to roll back to (F2.3) ---------------------- */}
      <StateVersionsPanel projectId={projectId} projectName={projectName} />

      {/* 4. Rotation confirmation ------------------------------------------- */}
      <Modal
        isOpen={confirmRotate}
        onClose={() => setConfirmRotate(false)}
        title="Rotate this project's key?"
        subtitle="Old key versions stay decryptable, so existing state keeps working."
        icon={<RotateCcw className="w-5 h-5" />}
        size="md"
      >
        <div className="space-y-4">
          <p className="text-sm text-slate-600 dark:text-slate-300">
            Rotation creates a new key version in OpenBao. Nothing is deleted and no
            state is rewritten by this action alone — the next plan/apply re-encrypts
            the state under the new version.
          </p>
          <div className="flex justify-end gap-2">
            <Button variant="ghost" size="sm" onClick={() => setConfirmRotate(false)}>
              Cancel
            </Button>
            <Button
              variant="primary"
              size="sm"
              isLoading={busyAction === 'rotate'}
              data-testid="settings-state-rotate-confirm"
              onClick={() => void handleRotate()}
            >
              Rotate key
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
};

export default StateSettingsPanel;
