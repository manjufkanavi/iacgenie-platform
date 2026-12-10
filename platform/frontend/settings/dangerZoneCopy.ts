// SPDX-License-Identifier: MPL-2.0
/**
 * Danger-zone copy — EVOLUTION-PLAN §5 U1.5.
 *
 * The wording depends on ONE fact: whether the backend can actually bring a
 * deleted project back. `projectService.deleteProject` is a SQL DELETE today
 * (see the evidence comment in `services/projectService.ts`), so the default
 * copy promises nothing. If a soft-delete ever lands, flip
 * `PROJECT_DELETION_MODE` and this file is the only place that changes.
 */
import { PROJECT_DELETION_MODE, type ProjectDeletionMode } from '../services/projectService';

export interface DangerZoneCopy {
  /** One-liner shown beside the Delete button. */
  summary: string;
  /** Full sentence shown inside the confirmation dialog, naming the victim. */
  confirmSentence: (projectName: string) => string;
}

export function projectDeletionCopy(mode: ProjectDeletionMode = PROJECT_DELETION_MODE): DangerZoneCopy {
  if (mode === 'soft') {
    return {
      summary: 'Projects are soft-deleted; contact your administrator within 30 days to restore.',
      confirmSentence: (name) =>
        `${name} is soft-deleted. Contact your administrator within 30 days to restore it.`,
    };
  }
  return {
    summary: 'This permanently deletes the project and its runs. This cannot be undone.',
    confirmSentence: (name) =>
      `This permanently deletes ${name} and its runs. This cannot be undone.`,
  };
}

/**
 * Vocabulary that would promise a recovery path. Tests assert the HARD copy
 * never contains these words; only a mocked soft-delete signal may.
 */
export const SOFT_DELETE_ONLY_WORDS = ['restore', 'recover', 'recycle bin', 'trash'];
