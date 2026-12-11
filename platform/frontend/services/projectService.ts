// SPDX-License-Identifier: MPL-2.0
import { getAuthHeaders, retryWithFreshToken } from "./authHeaders";
import { Project } from './db/adapters/IDatabaseAdapter';

/**
 * What `deleteProject` ACTUALLY does on the server — EVOLUTION-PLAN §5 U1.5.
 *
 * Evidence (read, not assumed):
 *   • `platform/backend/routers/projects.py::delete_project` delegates to
 *     `db.delete_project(...)`.
 *   • `platform/backend/db/adapters/postgres_adapter.py::delete_project` issues a
 *     SQLAlchemy `delete()` against the projects table — a HARD delete. There is
 *     no `deleted_at` column, no trash bin and no restore endpoint anywhere in
 *     the API surface.
 *
 * The danger-zone copy branches on this flag so the UI can never promise a
 * recovery path that does not exist. Flip it to 'soft' only together with a
 * backend that really retains the row.
 */
export type ProjectDeletionMode = 'hard' | 'soft';

export const PROJECT_DELETION_MODE: ProjectDeletionMode = 'hard';

/** Pulls `detail.message` out of a structured FastAPI error body; null when absent or unparseable. */
async function extractDetailMessage(response: Response): Promise<string | null> {
  try {
    const body = await response.json();
    const message = body?.detail?.message;
    return typeof message === 'string' && message ? message : null;
  } catch {
    return null;
  }
}

export const projectService = {
  /** Ordering contract (most-recently-updated first) lives in the store — see utils/projectDisplay.sortByUpdatedDesc. */
  async listProjects(): Promise<Project[]> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(`/api/projects`, { headers }, () => getAuthHeaders());
    if (!response.ok) throw new Error(`Failed to fetch projects: ${response.statusText}`);
    const data = await response.json();
    return data.projects || [];
  },

  async createProject(data: { name: string; description?: string }): Promise<Project> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(
      `/api/projects`,
      {
        method: 'POST',
        headers: {
          ...headers,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(data),
      },
      () => getAuthHeaders()
    );
    if (!response.ok) {
      // P0.5: the duplicate-name guard answers 409 with a structured detail —
      // surface its message instead of the bare status text.
      const detailMessage = await extractDetailMessage(response);
      if (detailMessage) throw new Error(detailMessage);
      throw new Error(`Failed to create project: ${response.statusText}`);
    }
    const result = await response.json();
    return result.project;
  },

  async getProject(id: string): Promise<Project> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(`/api/projects/${id}`, { headers }, () => getAuthHeaders());
    if (!response.ok) throw new Error(`Failed to fetch project: ${response.statusText}`);
    const result = await response.json();
    return result.project;
  },

  async updateProject(id: string, data: Partial<Project>): Promise<Project> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(
      `/api/projects/${id}`,
      {
        method: 'PUT',
        headers: {
          ...headers,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(data),
      },
      () => getAuthHeaders()
    );
    if (!response.ok) {
      // P0.5: same treatment as createProject — the rename guard's 409 carries
      // the reason under detail.message.
      const detailMessage = await extractDetailMessage(response);
      if (detailMessage) throw new Error(detailMessage);
      throw new Error(`Failed to update project: ${response.statusText}`);
    }
    const result = await response.json();
    return result.project;
  },

  async deleteProject(id: string): Promise<void> {
    const headers = getAuthHeaders();
    const response = await retryWithFreshToken(`/api/projects/${id}`, { headers }, () => getAuthHeaders());
    if (!response.ok) throw new Error(`Failed to delete project: ${response.statusText}`);
  },
};
