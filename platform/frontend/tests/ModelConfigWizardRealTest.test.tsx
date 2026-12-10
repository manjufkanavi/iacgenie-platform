// SPDX-License-Identifier: MPL-2.0
/**
 * VFY: "Test Connection" in the model-config wizard is a REAL round trip.
 *
 * SCHEME CHOICE (both halves, deliberately):
 *  1. A FULL RENDER of `ModelConfigPanel` - the house test bed already supports
 *     it (see tests/ModelConfigCustomProvider.test.tsx: store stub via
 *     vi.mock, ModelConfigCard stubbed away). Only the SERVICE is doubled here,
 *     so the wizard's own wiring - which fields travel, which status paints the
 *     card - is exercised for real rather than asserted from source text.
 *  2. PLUS a direct unit test of the extracted pure helper `mapTestOutcome`,
 *     which owns the verdict -> status/result translation. Rendering proves the
 *     happy path reaches it; the unit tests pin every branch of it.
 *
 * NOTHING here talks to a network: `services/modelConfigService` is mocked, and
 * the server-side probe itself is covered by
 * platform/backend/tests/unit/test_model_connectivity.py.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import ModelConfigPanel, { mapTestOutcome } from '../ModelConfigPanel';
import { testModelConfigNow } from '../services/modelConfigService';

const storeStub = {
  modelConfigs: [],
  isConfiguringModel: false,
  modelConfigError: null,
  testResults: {},
  fetchModelConfigs: vi.fn(),
  createModelConfig: vi.fn(),
  deleteModelConfig: vi.fn(),
  testModelConfig: vi.fn(),
  clearModelConfigError: vi.fn(),
  currentProject: { id: 'proj-1', name: 'Atlas Infra' },
  navigate: vi.fn(),
};

vi.mock('../store/useAppStore', () => ({
  useAppStore: () => storeStub,
}));

vi.mock('../services/modelConfigService', () => ({
  testModelConfigNow: vi.fn(),
}));

// Saved-config cards are out of scope (and carry a pre-existing bad relative
// import that only the build resolver forgives).
vi.mock('../model-config/ModelConfigCard', () => ({
  ModelConfigCard: () => <div data-testid="stub-model-config-card" />,
}));

const probe = vi.mocked(testModelConfigNow);

const OPEN_WIZARD_ON_CUSTOM_ENDPOINT = async () => {
  const user = userEvent.setup();
  render(<ModelConfigPanel />);
  await user.click(screen.getByTestId('add-model-config-button'));
  await user.click(screen.getByLabelText('Select Custom / OpenAI-Compatible as your AI provider'));
  await user.type(screen.getByTestId('model-base-url-input'), 'https://llm.internal/v1');
  // The custom provider ships a placeholder model id; replace it outright.
  const modelName = screen.getByTestId('model-custom-name-input');
  await user.clear(modelName);
  await user.type(modelName, 'meta-llama/Llama-3.1-70B');
  await user.type(screen.getByLabelText(/^API Key for /i), 'sk-real-key');
  return user;
};

beforeEach(() => {
  vi.clearAllMocks();
});

describe('the wizard sends the form it is showing', () => {
  it('probes the CURRENT project with every typed field', async () => {
    probe.mockResolvedValue({ success: true, message: 'Connection verified (12 ms)', status_code: 200 });
    const user = await OPEN_WIZARD_ON_CUSTOM_ENDPOINT();

    await user.click(screen.getByTestId('model-test-connection-button'));

    await waitFor(() => expect(probe).toHaveBeenCalledTimes(1));
    const [payload, projectId] = probe.mock.calls[0];
    expect(projectId).toBe('proj-1');
    expect(payload).toMatchObject({
      provider: 'custom',
      model_name: 'meta-llama/Llama-3.1-70B',
      base_url: 'https://llm.internal/v1',
      api_key: 'sk-real-key',
      timeout: 120,
      retry_attempts: 3,
      retry_delay: 1,
      headers: {},
      metadata: {},
    });
    expect(typeof payload.max_tokens).toBe('number');
    expect(typeof payload.temperature).toBe('number');
  });

  it('shows the spinner while the server is still asking the gateway', async () => {
    let release: ((value: { success: boolean; message: string }) => void) | undefined;
    probe.mockReturnValue(
      new Promise((resolve) => {
        release = resolve;
      }) as ReturnType<typeof probe>
    );
    const user = await OPEN_WIZARD_ON_CUSTOM_ENDPOINT();

    await user.click(screen.getByTestId('model-test-connection-button'));

    expect(await screen.findByText('Testing connection...')).toBeInTheDocument();
    release?.({ success: true, message: 'Connection verified (9 ms)' });
    expect(await screen.findByText('Connection successful')).toBeInTheDocument();
  });
});

describe('the server verdict is rendered, not invented', () => {
  it('paints success with the measured latency and HTTP status', async () => {
    probe.mockResolvedValue({
      success: true,
      message: 'Connection verified (137 ms)',
      response_time_ms: 137,
      status_code: 200,
    });
    const user = await OPEN_WIZARD_ON_CUSTOM_ENDPOINT();

    await user.click(screen.getByTestId('model-test-connection-button'));

    expect(await screen.findByText('Connection successful')).toBeInTheDocument();
    expect(screen.getByText(/Connection verified \(137 ms\)/)).toBeInTheDocument();
    expect(screen.getByText('HTTP 200')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Save Configuration/ })).toBeEnabled();
  });

  it('renders a REFUSED KEY as a failure carrying the server suggestions', async () => {
    probe.mockResolvedValue({
      success: false,
      message: 'The gateway refused the credentials (HTTP 401).',
      status_code: 401,
      suggestions: ['Check API key / gateway auth (some gateways reject unknown Host headers)'],
    });
    const user = await OPEN_WIZARD_ON_CUSTOM_ENDPOINT();

    await user.click(screen.getByTestId('model-test-connection-button'));

    expect(await screen.findByText(/Authentication failed/)).toBeInTheDocument();
    expect(screen.getByText(/refused the credentials/)).toBeInTheDocument();
    expect(
      screen.getByText('Check API key / gateway auth (some gateways reject unknown Host headers)')
    ).toBeInTheDocument();
    // A failed probe must not offer a one-click save-as-good.
    expect(screen.queryByRole('button', { name: /Save Configuration/ })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Save Anyway/ })).toBeInTheDocument();
  });

  it('falls back to a network error when the request itself blows up', async () => {
    probe.mockRejectedValue(new Error('Failed to test model configuration'));
    const user = await OPEN_WIZARD_ON_CUSTOM_ENDPOINT();

    await user.click(screen.getByTestId('model-test-connection-button'));

    expect(await screen.findByText(/Network error/)).toBeInTheDocument();
    expect(screen.getByText('Failed to test model configuration')).toBeInTheDocument();
  });
});

describe('mapTestOutcome (pure translation of a verdict)', () => {
  it('maps success onto the success card, fields intact', () => {
    const outcome = mapTestOutcome({
      success: true,
      message: 'Connection verified (42 ms)',
      response_time_ms: 42,
      status_code: 200,
      suggestions: [],
    });

    expect(outcome.status).toBe('success');
    expect(outcome.result).toEqual({
      success: true,
      message: 'Connection verified (42 ms)',
      response_time_ms: 42,
      status_code: 200,
      suggestions: [],
    });
  });

  it('maps failure onto the failure card and keeps suggestions ordered', () => {
    const outcome = mapTestOutcome({
      success: false,
      message: 'No model list at https://gw/v1/models (HTTP 404).',
      status_code: 404,
      suggestions: ['first', 'second'],
    });

    expect(outcome.status).toBe('failure');
    expect(outcome.result.success).toBe(false);
    expect(outcome.result.suggestions).toEqual(['first', 'second']);
  });

  it('tolerates a terse verdict (no timing, no status, no suggestions)', () => {
    const outcome = mapTestOutcome({ success: false, message: 'Boom.' });

    expect(outcome.status).toBe('failure');
    expect(outcome.result.status_code).toBeNull();
    expect(outcome.result.suggestions).toEqual([]);
    expect(outcome.result.response_time_ms).toBeUndefined();
  });
});
