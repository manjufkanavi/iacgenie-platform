// SPDX-License-Identifier: MPL-2.0
import { getAuthHeaders } from "./authHeaders";

/**
 * F6.6 — typed client for the brownfield IMPORT endpoints (`/api/import/...`).
 *
 * Mirrors `auditLogService`: same-origin fetch, shared auth headers, and a thrown
 * Error carrying the HTTP status whenever the backend answers with a failure.
 * Callers (see pages/ImportWizardPage.tsx) surface that message verbatim with a
 * Retry — the import flow never substitutes demo data for a failed request.
 */

export type ImportSessionStatus =
  | 'pending'
  | 'discovering'
  | 'discovered'
  | 'generating'
  | 'review_ready'
  | 'adopting'
  | 'adopted'
  | 'failed';

export interface ImportSession {
  id: string;
  project_id: string;
  status: ImportSessionStatus;
  cloud_account_ref?: string;
  created_at: string;
  error?: string;
}

export interface InventoryItem {
  id: string;
  service: string;
  resource_type: string;
  cloud_id: string;
  tags: Record<string, string>;
  selected: boolean;
}

export type ArtifactKind = 'skeleton' | 'import_blocks' | 'residual_diff' | 'report';

export interface ImportArtifact {
  kind: ArtifactKind;
  content?: string;
  url?: string;
}

export interface ResidualSummary {
  create: number;
  update: number;
  destroy: number;
}

export interface GuardOptions {
  prevent_destroy: boolean;
  ignore_changes_all: boolean;
}

export interface AdoptRequest {
  branch_name?: string;
  guards: GuardOptions;
}

export interface AdoptResult {
  repo_ref: string;
  branch: string;
  state_version_before: number;
  state_version_after: number;
  guards: GuardOptions;
}

export interface CreateSessionRequest {
  role_arn: string;
  external_id?: string;
  regions: string[];
  credential_label?: string;
}

const jsonHeaders = (): Record<string, string> => ({
  ...getAuthHeaders(),
  'Content-Type': 'application/json',
});

export const importService = {
  async createImportSession(projectId: string, req: CreateSessionRequest): Promise<ImportSession> {
    const response = await fetch('/api/import/sessions', {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify({ ...req, project_id: projectId }),
    });
    if (!response.ok) throw new Error(`Could not create import session: HTTP ${response.status}`);
    return (await response.json()) as ImportSession;
  },

  async getImportSession(id: string): Promise<ImportSession> {
    const response = await fetch(`/api/import/sessions/${id}`, { headers: getAuthHeaders() });
    if (!response.ok) throw new Error(`Could not load import session: HTTP ${response.status}`);
    return (await response.json()) as ImportSession;
  },

  async getImportInventory(id: string): Promise<{ items: InventoryItem[] }> {
    const response = await fetch(`/api/import/sessions/${id}/inventory`, { headers: getAuthHeaders() });
    if (!response.ok) throw new Error(`Could not load discovered inventory: HTTP ${response.status}`);
    return (await response.json()) as { items: InventoryItem[] };
  },

  async updateSelection(id: string, selectedItemIds: string[]): Promise<void> {
    const response = await fetch(`/api/import/sessions/${id}/selection`, {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify({ selected_item_ids: selectedItemIds }),
    });
    if (!response.ok) throw new Error(`Could not save resource selection: HTTP ${response.status}`);
  },

  async startGenerate(id: string): Promise<ImportSession> {
    const response = await fetch(`/api/import/sessions/${id}/generate`, {
      method: 'POST',
      headers: jsonHeaders(),
    });
    if (!response.ok) throw new Error(`Could not start configuration generation: HTTP ${response.status}`);
    return (await response.json()) as ImportSession;
  },

  async getImportArtifacts(
    id: string
  ): Promise<{ artifacts: ImportArtifact[]; residual_summary?: ResidualSummary }> {
    const response = await fetch(`/api/import/sessions/${id}/artifacts`, { headers: getAuthHeaders() });
    if (!response.ok) throw new Error(`Could not load generated artifacts: HTTP ${response.status}`);
    return (await response.json()) as { artifacts: ImportArtifact[]; residual_summary?: ResidualSummary };
  },

  async adoptImportSession(id: string, req: AdoptRequest): Promise<AdoptResult> {
    const response = await fetch(`/api/import/sessions/${id}/adopt`, {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify(req),
    });
    if (!response.ok) throw new Error(`Could not adopt imported infrastructure: HTTP ${response.status}`);
    return (await response.json()) as AdoptResult;
  },
};

export default importService;
