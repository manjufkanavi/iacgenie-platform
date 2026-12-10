// SPDX-License-Identifier: MPL-2.0
/**
 * LIVE connectivity probe for the AI-model-config wizard.
 *
 * CONTRACT CONSUMED HERE (implemented server-side by
 * `platform/backend/services/model_connectivity.py`, routed by
 * `routers/crud.py::test_model_config_body`):
 *   POST /api/model-configs/{project_id}/test-body -> { result: verdict }
 *
 * WHY IT EXISTS: "Test Connection" used to sleep 1.5s and invent a verdict.
 * This call makes the SERVER talk to the gateway with the key exactly as typed,
 * so a green tick means the generator will really be able to reach the model.
 * The endpoint writes NOTHING - it probes an unsaved form.
 *
 * FETCH IDIOM: `services/teamMemberService.ts` (plain fetch + `getAuthHeaders`)
 * hardened with `retryWithFreshToken()` and `API_BASE`, mirroring
 * `services/driftService.ts`, so an expired token refreshes instead of dropping
 * the operator out of the wizard mid-probe.
 */
import { API_BASE } from '../apiBase';
import { getAuthHeaders, readApiError, retryWithFreshToken } from './authHeaders';
import { ModelConfig } from './db/adapters/IDatabaseAdapter';

/** Verdict shaped by `services.model_connectivity.test_connection`. */
export interface ModelConnectivityResult {
  success: boolean;
  message: string;
  response_time_ms?: number;
  status_code?: number | null;
  suggestions?: string[];
}

/** Unsaved-form payload == backend `schemas.crud_schemas.ModelConfigCreate`. */
export interface ModelConfigTestPayload {
  provider: string;
  model_name: string;
  base_url: string;
  api_key: string;
  max_tokens?: number;
  temperature?: number;
  timeout?: number;
  retry_attempts?: number;
  retry_delay?: number;
  headers?: Record<string, string>;
  metadata?: Record<string, unknown>;
}

/**
 * Probe an unsaved configuration NOW.
 *
 * `projectId` is REQUIRED: the probe is project-scoped (ownership check lives
 * server-side), and the wizard always knows it. Throws on transport/HTTP
 * failure - a refused HANDSHAKE is not a throw, it arrives as `success:false`.
 */
export async function testModelConfigNow(
  payload: ModelConfigTestPayload,
  projectId: string
): Promise<ModelConnectivityResult> {
  if (!projectId) {
    throw new Error('A project is required to test a model configuration');
  }
  const response = await retryWithFreshToken(
    `${API_BASE ?? ''}/api/model-configs/${encodeURIComponent(projectId)}/test-body`,
    {
      method: 'POST',
      headers: {
        ...getAuthHeaders(),
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
    },
    () => getAuthHeaders()
  );
  if (!response.ok) throw await readApiError(response, 'Failed to test model configuration');

  const parsed: unknown = await response.json();
  const envelope = parsed as { result?: unknown } | null;
  // The route answers {"result": {...}}; a bare verdict is tolerated so an
  // envelope-unwrapping proxy cannot wedge the wizard.
  const verdictSource =
    envelope && typeof envelope === 'object' && envelope.result != null ? envelope.result : parsed;
  const verdict = verdictSource as ModelConnectivityResult;
  if (!verdict || typeof verdict.message !== 'string') {
    throw new Error('The connectivity test returned an unreadable response');
  }
  return verdict;
}

export const modelConfigService = {
  async listModelConfigs(projectId: string): Promise<ModelConfig[]> {
    const headers = getAuthHeaders();
    const response = await fetch(`/api/model-configs/${projectId}`, { headers });
    if (!response.ok) throw new Error(`Failed to fetch model configs: ${response.statusText}`);
    const data = await response.json();
    const configs = data.configs || [];
    return configs.map((c: any) => ({
      ...c,
      projectId: c.project_id || c.projectId || projectId,
      model_name: c.model_name || c.model || '',
    }));
  },

  async createModelConfig(projectId: string, data: Omit<ModelConfig, 'id' | 'createdAt' | 'updatedAt'>): Promise<ModelConfig> {
    const headers = getAuthHeaders();
    const payload = {
      ...data,
      project_id: projectId,
      model_name: data.model_name || (data as any).model || '',
    };
    const response = await fetch(`/api/model-configs/${projectId}`, {
      method: 'POST',
      headers: {
        ...headers,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
    });
    if (!response.ok) throw new Error(`Failed to create model config: ${response.statusText}`);
    const result = await response.json();
    return {
      ...result,
      projectId: result.project_id || result.projectId || projectId,
      model_name: result.model_name || result.model || '',
    };
  },

  async getModelConfig(projectId: string, configId: string): Promise<ModelConfig | null> {
    const headers = getAuthHeaders();
    const response = await fetch(`/api/model-configs/${projectId}/${configId}`, { headers });
    if (response.status === 404) return null;
    if (!response.ok) throw new Error(`Failed to fetch model config: ${response.statusText}`);
    const result = await response.json();
    return {
      ...result,
      projectId: result.project_id || result.projectId || projectId,
      model_name: result.model_name || result.model || '',
    };
  },

  async updateModelConfig(projectId: string, configId: string, data: Partial<ModelConfig>): Promise<ModelConfig> {
    const headers = getAuthHeaders();
    const payload = {
      ...data,
      project_id: projectId,
      model_name: data.model_name || (data as any).model,
    };
    const response = await fetch(`/api/model-configs/${projectId}/${configId}`, {
      method: 'PUT',
      headers: {
        ...headers,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
    });
    if (!response.ok) throw new Error(`Failed to update model config: ${response.statusText}`);
    const result = await response.json();
    return {
      ...result,
      projectId: result.project_id || result.projectId || projectId,
      model_name: result.model_name || result.model || '',
    };
  },

  async deleteModelConfig(projectId: string, configId: string): Promise<void> {
    const headers = getAuthHeaders();
    const response = await fetch(`/api/model-configs/${projectId}/${configId}`, {
      method: 'DELETE',
      headers,
    });
    if (!response.ok) throw new Error(`Failed to delete model config: ${response.statusText}`);
  },

  // Exposed both ways on purpose: the wizard imports the named function, older
  // callers reach it off the object.
  testModelConfigNow,
};