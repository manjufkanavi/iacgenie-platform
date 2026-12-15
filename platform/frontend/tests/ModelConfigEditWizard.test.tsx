// SPDX-License-Identifier: MPL-2.0
/**
 * ST-7 — Edit is a REAL update round trip, and local detection tells the truth.
 *
 * House style (precedent: ModelConfigCustomProvider / ModelConfigWizardRealTest):
 * the store is stubbed via vi.mock, the probe service is doubled, and the
 * saved-config card is stubbed WITH an Edit button so the panel's real onEdit
 * wiring is exercised. Nothing here touches the network.
 */
import fs from 'node:fs';
import path from 'node:path';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import ModelConfigPanel from '../ModelConfigPanel';
import { testModelConfigNow } from '../services/modelConfigService';
import { probeModelHealth } from '../services/llmHealth';
import toastMock from 'react-hot-toast';

const storeStub = {
  modelConfigs: [
    {
      id: 'cfg-1',
      projectId: 'proj-1',
      provider: 'custom',
      model_name: 'old-model',
      base_url: 'https://llm.internal/v1',
      max_tokens: 4096,
      temperature: 10, // postgres percent-scale spelling -> prefills as 0.1
      timeout: 90,
      retry_attempts: 2,
      retry_delay: 2,
      headers: {},
      metadata: {},
    },
  ],
  isConfiguringModel: false,
  modelConfigError: null,
  testResults: {},
  fetchModelConfigs: vi.fn(),
  createModelConfig: vi.fn(),
  updateModelConfig: vi.fn(),
  deleteModelConfig: vi.fn(),
  testModelConfig: vi.fn(),
  clearModelConfigError: vi.fn(),
  currentProject: { id: 'proj-1', name: 'Atlas Infra' },
  navigate: vi.fn(),
};

vi.mock('../store/useAppStore', () => ({ useAppStore: () => storeStub }));
vi.mock('../services/modelConfigService', () => ({ testModelConfigNow: vi.fn() }));
vi.mock('../services/llmHealth', () => ({
  DEFAULT_LOCAL_LLM_BASE_URL: 'http://127.0.0.1:8000/v1',
  normalizeLlmBaseUrl: (u?: string | null) => (u && u.trim()) || 'http://127.0.0.1:8000/v1',
  probeModelHealth: vi.fn(),
}));
vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}));
vi.mock('../model-config/ModelConfigCard', () => ({
  ModelConfigCard: ({ config, onEdit }: any) => (
    <button data-testid={`edit-${config.id}`} onClick={onEdit}>Edit</button>
  ),
}));

const probe = vi.mocked(testModelConfigNow);
const healthProbe = vi.mocked(probeModelHealth);
const toast = toastMock as unknown as { success: ReturnType<typeof vi.fn>; error: ReturnType<typeof vi.fn> };

const PANEL_SOURCE = fs.readFileSync(path.resolve(__dirname, '../ModelConfigPanel.tsx'), 'utf8');

beforeEach(() => {
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe('ST-7 edit is a real update', () => {
  it('edit opens the SAME wizard pre-filled, key blank with the keep-current hint', async () => {
    const user = userEvent.setup();
    render(<ModelConfigPanel />);

    await user.click(screen.getByTestId('edit-cfg-1'));

    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.getByText('Edit Model Configuration')).toBeInTheDocument();

    const baseUrl = screen.getByTestId('model-base-url-input') as HTMLInputElement;
    expect(baseUrl.value).toBe('https://llm.internal/v1');

    const modelName = screen.getByTestId('model-custom-name-input') as HTMLInputElement;
    expect(modelName.value).toBe('old-model');

    const keyInput = screen.getByLabelText(/^API Key for /i) as HTMLInputElement;
    expect(keyInput.value).toBe('');
    expect(screen.getByText(/Leave blank to keep the current key/i)).toBeInTheDocument();
  });

  it('submitting an edit calls store.updateModelConfig with the form and OMITS the blank key', async () => {
    storeStub.updateModelConfig.mockResolvedValue(true);

    const user = userEvent.setup();
    render(<ModelConfigPanel />);
    await user.click(screen.getByTestId('edit-cfg-1'));
    // Blank key -> Test is disabled by design (it could not see the stored
    // key), so the Continue escape hatch carries us to step 3 untested.
    await user.click(screen.getByTestId('model-continue-button'));
    expect(probe).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: /Update Configuration/ }));

    await waitFor(() => expect(storeStub.updateModelConfig).toHaveBeenCalledTimes(1));
    const [configId, payload] = storeStub.updateModelConfig.mock.calls[0];
    expect(configId).toBe('cfg-1');
    expect(payload).toEqual(expect.objectContaining({
      provider: 'custom',
      model_name: 'old-model',
      base_url: 'https://llm.internal/v1',
      max_tokens: 4096,
      temperature: 0.1, // 10 (percent-scale) normalized on prefill
      timeout: 90,
      retry_attempts: 2,
      retry_delay: 2,
    }));
    // CRITICAL: a blank key must NEVER travel as "" — the adapters would blank
    // the stored key. Omitted = preserved server-side.
    expect(payload).not.toHaveProperty('api_key');
    expect(storeStub.createModelConfig).not.toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalled();
  });

  it('a typed key travels; a changed model name travels', async () => {
    probe.mockResolvedValue({ success: true, message: 'ok' });
    storeStub.updateModelConfig.mockResolvedValue(true);

    const user = userEvent.setup();
    render(<ModelConfigPanel />);
    await user.click(screen.getByTestId('edit-cfg-1'));

    await user.type(screen.getByLabelText(/^API Key for /i), 'sk-new-secret');
    const modelName = screen.getByTestId('model-custom-name-input');
    await user.clear(modelName);
    await user.type(modelName, 'new-model');

    await user.click(screen.getByTestId('model-test-connection-button'));
    await waitFor(() => expect(probe).toHaveBeenCalledTimes(1));
    await user.click(screen.getByRole('button', { name: /Update Configuration/ }));

    await waitFor(() => expect(storeStub.updateModelConfig).toHaveBeenCalledTimes(1));
    const [, payload] = storeStub.updateModelConfig.mock.calls[0];
    expect(payload).toMatchObject({ api_key: 'sk-new-secret', model_name: 'new-model' });
  });

  it('a failed update keeps the wizard open and toasts the failure', async () => {
    storeStub.updateModelConfig.mockResolvedValue(false);

    const user = userEvent.setup();
    render(<ModelConfigPanel />);
    await user.click(screen.getByTestId('edit-cfg-1'));
    await user.click(screen.getByTestId('model-continue-button'));
    await user.click(screen.getByRole('button', { name: /Update Configuration/ }));

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(toast.success).not.toHaveBeenCalled();
  });

  it('edit with a blank key on an api-key provider offers Continue instead of a doomed probe', async () => {
    const user = userEvent.setup();
    render(<ModelConfigPanel />);
    await user.click(screen.getByTestId('edit-cfg-1'));

    // Step 2, key intentionally blank: the probe cannot see the STORED key, so
    // testing is disabled and the quiet escape hatch appears.
    expect(screen.getByTestId('model-test-connection-button')).toBeDisabled();
    const continueButton = screen.getByTestId('model-continue-button');
    expect(continueButton).toBeInTheDocument();

    await user.click(continueButton);

    const updateButton = screen.getByRole('button', { name: /Update Configuration/ });
    expect(updateButton).toBeEnabled();
    expect(probe).not.toHaveBeenCalled();
  });
});

describe('ST-7 local-provider detection is honest', () => {
  it('lmstudio detection routes reachability through the backend relay and never says \'port 1234\'', async () => {
    healthProbe.mockResolvedValue({
      ok: false,
      latencyMs: null,
      detail: 'Cannot reach http://localhost:1234/v1 — connection refused',
    });

    const user = userEvent.setup();
    render(<ModelConfigPanel />);
    await user.click(screen.getByTestId('add-model-config-button'));
    await user.click(screen.getByLabelText(/Select LM Studio/i));

    await waitFor(() => expect(healthProbe).toHaveBeenCalledTimes(1));
    // The relay is asked about the CONFIGURED base, not a hardcoded guess.
    expect(healthProbe.mock.calls[0][0]).toBe('http://localhost:1234/v1/chat/completions');

    // The verdict's own words are painted, not a rewritten port myth.
    expect(await screen.findByText(/Cannot reach http:\/\/localhost:1234\/v1 — connection refused/))
      .toBeInTheDocument();

    // Source-level: both fabricated "port 1234" copy strings are gone for good.
    expect(PANEL_SOURCE).not.toContain('port 1234');
  });

  it('reachable-but-unlistable falls back to manual model entry', async () => {
    healthProbe.mockResolvedValue({ ok: true, latencyMs: 5, detail: 'OK' });
    vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('loopback/CORS blocked'))));

    const user = userEvent.setup();
    render(<ModelConfigPanel />);
    await user.click(screen.getByTestId('add-model-config-button'));
    await user.click(screen.getByLabelText(/Select LM Studio/i));

    // The browser cannot enumerate — say so AND hand back a way in.
    const manualInput = await screen.findByTestId('model-custom-name-input');
    expect(manualInput).toBeInTheDocument();
    expect(await screen.findByText(/Type the model name below/i)).toBeInTheDocument();
  });
});
