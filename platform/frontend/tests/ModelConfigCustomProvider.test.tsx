// SPDX-License-Identifier: MPL-2.0
/**
 * U1.6 — one spelling of the "add a model configuration" CTA, and the
 * "Custom (OpenAI-compatible)" provider is a real, validated choice.
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import ModelConfigPanel from '../ModelConfigPanel';
import { ADD_MODEL_CONFIGURATION_LABEL } from '../constants/models';
import { PROVIDERS } from '../constants/providers';
import { baseUrlErrorMessage, isValidBaseUrl } from '../model-config/customProvider';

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

// Saved-config cards are out of scope here (and carry a pre-existing bad
// relative import that only the build resolver forgives).
vi.mock('../model-config/ModelConfigCard', () => ({
  ModelConfigCard: () => <div data-testid="stub-model-config-card" />,
}));

beforeEach(() => {
  vi.clearAllMocks();
});

describe('base URL validation', () => {
  it('accepts only http(s) endpoints', () => {
    expect(isValidBaseUrl('https://llm.internal/v1/chat/completions')).toBe(true);
    expect(isValidBaseUrl('http://localhost:11434/v1')).toBe(true);
    expect(isValidBaseUrl('ftp://localhost')).toBe(false);
    expect(isValidBaseUrl('localhost:11434')).toBe(false);
    expect(isValidBaseUrl('')).toBe(false);
  });

  it('explains what is wrong instead of staying silent', () => {
    expect(baseUrlErrorMessage('')).toMatch(/required/i);
    expect(baseUrlErrorMessage('ftp://x')).toMatch(/http:\/\/ or https:\/\//);
    expect(baseUrlErrorMessage('https://x')).toBeNull();
  });
});

describe('call to action', () => {
  it('ships exactly one label, sourced from constants', () => {
    expect(ADD_MODEL_CONFIGURATION_LABEL).toBe('+ Add model configuration');

    const source = fs.readFileSync(path.resolve(__dirname, '../ModelConfigPanel.tsx'), 'utf8');
    expect(source).not.toContain('+ Add Model Config\n');
    expect(source).not.toContain('+ Add Model Configuration');
    expect(source.match(/\{ADD_MODEL_CONFIGURATION_LABEL\}/g)?.length).toBeGreaterThanOrEqual(2);
  });
});

describe('custom provider in the wizard', () => {
  it('surfaces base URL, API key and model name, and gates progression on a valid URL', async () => {
    const user = userEvent.setup();
    render(<ModelConfigPanel />);

    await user.click(screen.getByTestId('add-model-config-button'));

    const customCard = screen.getByLabelText('Select Custom / OpenAI-Compatible as your AI provider');
    expect(customCard).toBeInTheDocument();
    await user.click(customCard);

    // Base URL starts EMPTY on purpose: the registry default is a placeholder host.
    const baseUrl = screen.getByTestId('model-base-url-input') as HTMLInputElement;
    expect(baseUrl.value).toBe('');
    expect(screen.getByTestId('model-base-url-error')).toHaveTextContent(/required/i);

    await user.type(baseUrl, 'ftp://not-an-endpoint');
    expect(screen.getByTestId('model-base-url-error')).toHaveTextContent(/must start with http/);

    const testButton = screen.getByTestId('model-test-connection-button');
    expect(testButton).toBeDisabled();

    await user.clear(baseUrl);
    await user.type(baseUrl, 'https://llm.internal/v1/chat/completions');
    expect(screen.queryByTestId('model-base-url-error')).not.toBeInTheDocument();

    // Still blocked until the model name is typed (custom endpoints have no catalogue).
    expect(testButton).toBeDisabled();
    expect(screen.getByTestId('model-custom-name-input')).toBeInTheDocument();
    expect(screen.getByLabelText(/^API Key for /i)).toBeInTheDocument();

    await user.type(screen.getByTestId('model-custom-name-input'), 'meta-llama/llama-3.1-70b');
    await user.type(screen.getByLabelText(/^API Key for /i), 'sk-local-secret');
    expect(testButton).toBeEnabled();
  });

  it('keeps the registry copy of the custom provider intact', () => {
    const custom = PROVIDERS.find((provider) => provider.id === 'custom');
    expect(custom?.name).toMatch(/OpenAI-Compatible/i);
    expect(custom?.supportsApiKey).toBe(true);
  });
});
