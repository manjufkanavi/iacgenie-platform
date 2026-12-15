// SPDX-License-Identifier: MPL-2.0
import React, { useState } from 'react';
import { Archive, ShieldAlert, Trash2 } from 'lucide-react';
import Card from '../ui/Card';
import Button from '../ui/Button';
import DeleteConfirmModal from '../ui/DeleteConfirmModal';
import { errorMessage } from './utils/errorMessage';
import PermissionDenied from '../components/ui/PermissionDenied';
import { useAbilities } from '../hooks/useAbilities';
import { projectService } from '../services/projectService';
import { projectDeletionCopy } from './dangerZoneCopy';
import { auditLogService } from '../services/auditLogService';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import toast from 'react-hot-toast';

/**
 * Danger Zone — EVOLUTION-PLAN §5 U1.5.
 *
 * Lives in its OWN Settings tab ("Advanced", last position) instead of dangling
 * under the AI Models tab or floating above every tab. Both destructive actions
 * demand the project name typed EXACTLY (case-sensitive) before the confirm
 * button unlocks, and the copy describes what the API really does:
 * `projectService.deleteProject` is backed by a SQL DELETE (hard delete), so we
 * say "cannot be undone" and never mention restoration.
 */

export type DangerActionKind = 'archive' | 'restore' | 'delete';

interface DangerZonePanelProps {
  projectId: string;
  projectName?: string | null;
  /** Current lifecycle status; 'archived' switches the archive row into a Restore card. */
  projectStatus?: string;
  /** Hide the whole panel (e.g. no project selected yet). */
  disabled?: boolean;
}

/** Best-effort audit trail. A missing/failing audit service must never block a delete. */
async function logDangerAction(
  projectId: string,
  kind: DangerActionKind,
  details: Record<string, unknown>,
): Promise<void> {
  try {
    const service = auditLogService as unknown as {
      createAuditLog?: (id: string, payload: Record<string, unknown>) => Promise<unknown>;
    };
    if (service && typeof service.createAuditLog === 'function') {
      await service.createAuditLog(projectId, {
        action: 'project.danger_action',
        resource: 'project',
        details: { dangerAction: kind, ...details },
      });
    }
  } catch {
    // Auditing is advisory — swallow so the destructive action still completes.
  }
}

const DangerZonePanel: React.FC<DangerZonePanelProps> = ({ projectId, projectName, projectStatus, disabled = false }) => {
  const displayName = (projectName || '').trim() || 'Untitled Project';
  // undefined -> not archived -> existing UI, so stale cached projects behave as today.
  const isArchived = projectStatus === 'archived';
  const deletionCopy = projectDeletionCopy();

  // F8.4 - the abilities endpoint knows about org memberships and per-project
  // overrides; the role alone does not. Destructive verbs are admin-or-above on
  // the backend, so a viewer/ordinary member is told WHY the button is gone
  // instead of wondering whether the feature exists.
  const abilities = useAbilities({ projectId });
  const canArchive = abilities.can('project:archive');
  const canDelete = abilities.can('project:delete');

  const [openAction, setOpenAction] = useState<DangerActionKind | null>(null);
  const [confirmation, setConfirmation] = useState('');
  const [isWorking, setIsWorking] = useState(false);

  const closeModals = () => {
    if (isWorking) return;
    setOpenAction(null);
    setConfirmation('');
  };

  const forgetCurrentProject = () => {
    useAppStore.setState({ currentProject: null });
    // Direct state write on purpose: `setCurrentProjectId('')` would fire a fetch
    // for an id that no longer exists and toast a phantom failure.
    useProjectStore.setState({ currentProjectId: '', currentProject: null });
    try {
      localStorage.removeItem('currentProjectId');
    } catch {
      // Storage can be unavailable (private mode) — not fatal.
    }
  };

  // Only used by restore: flips the panel out of the Archived state without a
  // refetch round-trip. Archive/delete keep their existing forgetCurrentProject behavior.
  const patchLocalStatus = (status: string) => {
    const app = useAppStore.getState();
    if (app.currentProject?.id === projectId) {
      useAppStore.setState({ currentProject: { ...app.currentProject, status } });
    }
    useAppStore.setState({
      projects: (app.projects || []).map((p) => (p.id === projectId ? { ...p, status } : p)),
    });
  };

  const handleConfirm = async () => {
    if (!projectId) {
      toast.error('No project selected.');
      return;
    }
    // Defence in depth: the modal already gates the button, re-check here.
    if (confirmation !== displayName) {
      toast.error('Project name does not match. Please verify capitalisation.');
      return;
    }

    setIsWorking(true);
    try {
      if (openAction === 'delete') {
        await projectService.deleteProject(projectId);
        toast.success(`Project "${displayName}" deleted.`);
      } else if (openAction === 'archive') {
        const updated = await projectService.updateProject(projectId, { status: 'archived' });
        if (updated?.status !== 'archived') {
          throw new Error('The server did not confirm the archive.');
        }
        toast.success(`Project "${displayName}" archived.`);
      } else if (openAction === 'restore') {
        const updated = await projectService.updateProject(projectId, { status: 'active' });
        if (updated?.status !== 'active') {
          throw new Error('The server did not confirm the restore.');
        }
        toast.success(`Project "${displayName}" restored.`);
        patchLocalStatus('active');
      }
      await logDangerAction(projectId, openAction ?? 'delete', { projectName: displayName });
      if (openAction !== 'restore') {
        forgetCurrentProject();
      }
      setOpenAction(null);
      setConfirmation('');
    } catch (error: any) {
      const verb = openAction === 'archive' ? 'archive' : openAction === 'restore' ? 'restore' : 'delete';
      toast.error(errorMessage(error, `Failed to ${verb} project`));
    } finally {
      setIsWorking(false);
    }
  };

  if (disabled) {
    return (
      <Card data-testid="danger-zone-unavailable" className="border-slate-200">
        <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Danger Zone</h2>
        <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
          Create or select a project first — archiving and deletion act on a specific project.
        </p>
      </Card>
    );
  }

  return (
    <div className="space-y-6" data-testid="danger-zone-panel">
      <Card className="border-red-500/50" data-testid="danger-zone-card">
        <div className="flex items-center gap-2">
          <ShieldAlert className="w-5 h-5 text-red-600" />
          <h2 className="text-lg font-semibold text-red-600">Danger Zone</h2>
        </div>
        <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
          Irreversible project actions for <span className="font-semibold">{displayName}</span>. Each one asks you to
          type the project name before it can run.
        </p>

        {!isArchived ? (
          <div className="mt-4 flex flex-col sm:flex-row sm:items-center sm:justify-between border-t border-slate-200 dark:border-slate-600 pt-4">
            <div>
              <h3 className="font-semibold text-slate-900 dark:text-slate-50 flex items-center gap-2">
                <Archive className="w-4 h-4" /> Archive this project
              </h3>
              <p className="text-sm text-slate-500 dark:text-slate-400">
                Mark this project read-only and hide it from the default project lists.
              </p>
            </div>
            {canArchive ? (
              <Button
                variant="secondary"
                className="mt-2 sm:mt-0"
                data-testid="danger-archive-button"
                onClick={() => { setConfirmation(''); setOpenAction('archive'); }}
              >
                Archive Project
              </Button>
            ) : (
              <PermissionDenied
                compact
                className="mt-2 sm:mt-0 sm:max-w-xs"
                action="project:archive"
                requiredRole="admin"
                title="Only an admin can archive this project"
              />
            )}
          </div>
        ) : (
          <div className="mt-4 flex flex-col sm:flex-row sm:items-center sm:justify-between border-t border-slate-200 dark:border-slate-600 pt-4">
            <div>
              <h3 className="font-semibold text-slate-900 dark:text-slate-50 flex items-center gap-2" data-testid="danger-archived-heading">
                <Archive className="w-4 h-4" /> This project is archived
              </h3>
              <p className="text-sm text-slate-500 dark:text-slate-400">
                Restoring sets the project status back to active. Nothing was deleted while it was archived.
              </p>
            </div>
            {canArchive ? (
              <Button
                variant="secondary"
                className="mt-2 sm:mt-0"
                data-testid="danger-restore-button"
                onClick={() => { setConfirmation(''); setOpenAction('restore'); }}
              >
                Restore Project
              </Button>
            ) : (
              <PermissionDenied
                compact
                className="mt-2 sm:mt-0 sm:max-w-xs"
                action="project:archive"
                requiredRole="admin"
                title="Only an admin can restore this project"
              />
            )}
          </div>
        )}

        <div className="mt-4 flex flex-col sm:flex-row sm:items-center sm:justify-between border-t border-slate-200 dark:border-slate-600 pt-4">
          <div>
            <h3 className="font-semibold text-slate-900 dark:text-slate-50 flex items-center gap-2">
              <Trash2 className="w-4 h-4" /> Delete this project
            </h3>
            <p className="text-sm text-slate-500 dark:text-slate-400" data-testid="danger-delete-copy">
              {deletionCopy.summary}
            </p>
          </div>
          {canDelete ? (
            <Button
              variant="danger"
              className="mt-2 sm:mt-0"
              data-testid="danger-delete-button"
              onClick={() => { setConfirmation(''); setOpenAction('delete'); }}
            >
              Delete Project
            </Button>
          ) : (
            <PermissionDenied
              compact
              className="mt-2 sm:mt-0 sm:max-w-xs"
              action="project:delete"
              requiredRole="admin"
              title="Only an admin can delete this project"
            />
          )}
        </div>
      </Card>

      <DeleteConfirmModal
        open={openAction === 'delete'}
        onClose={closeModals}
        title="Delete Project"
        confirmWord={displayName}
        confirmLabel="Delete Project"
        caseSensitive
        loading={isWorking}
        onTextChange={setConfirmation}
        description={
          <p className="text-sm text-slate-600 dark:text-slate-400" data-testid="danger-modal-description">
            {deletionCopy.confirmSentence(displayName)}
          </p>
        }
        helpText={`Type “${displayName}” exactly (capitalisation included) to enable the delete button.`}
        onConfirm={handleConfirm}
      />

      <DeleteConfirmModal
        open={openAction === 'archive'}
        onClose={closeModals}
        title="Archive Project"
        confirmWord={displayName}
        confirmLabel="Archive Project"
        loadingLabel="Archiving..."
        caseSensitive
        loading={isWorking}
        onTextChange={setConfirmation}
        description={
          <p className="text-sm text-slate-600 dark:text-slate-400">
            Archives <strong>{displayName}</strong>: the project stops appearing in the default lists and is marked
            read-only. Archiving does not erase anything.
          </p>
        }
        helpText={`Type “${displayName}” exactly (capitalisation included) to enable the archive button.`}
        onConfirm={handleConfirm}
      />

      <DeleteConfirmModal
        open={openAction === 'restore'}
        onClose={closeModals}
        title="Restore Project"
        confirmWord={displayName}
        confirmLabel="Restore Project"
        loadingLabel="Restoring..."
        caseSensitive
        loading={isWorking}
        onTextChange={setConfirmation}
        description={
          <p className="text-sm text-slate-600 dark:text-slate-400">
            Restores <strong>{displayName}</strong> to active status. Archiving hid nothing and
            deleted nothing — this simply flips the status back.
          </p>
        }
        helpText={`Type “${displayName}” exactly (capitalisation included) to enable the restore button.`}
        onConfirm={handleConfirm}
      />
    </div>
  );
};

export default DangerZonePanel;
