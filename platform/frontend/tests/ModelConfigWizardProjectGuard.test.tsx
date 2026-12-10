// SPDX-License-Identifier: MPL-2.0
/**
 * The model-config wizard must never invent a project.
 *
 * A model configuration is scoped to a PROJECT on the server: creating one, or
 * probing connectivity for one, hits /api/model-configs/<project>/... which the
 * backend answers with 403 "Only project owners and admins..." whenever the
 * caller is not a member. Feeding that endpoint a hard-coded stand-in project
 * id therefore converted the truthful situation - "no project selected yet" -
 * into a PERMISSION error, sending users hunting for a rights problem they do
 * not have while their rows stayed invisible.
 *
 * HOUSE STYLE NOTE: this is a SOURCE-LEVEL suite on purpose (precedent:
 * tests/ModelConfigCustomProvider.test.tsx reads ../ModelConfigPanel.tsx). The
 * behaviour under test is what leaves the component when a project is ABSENT,
 * and the surrounding panel legitimately swaps itself out for a "no project"
 * screen in that state, so the assertions are made against the shipped source,
 * backed by the states that ARE reachable through a real render (including a
 * project swapped in while the wizard is already open).
 */
import fs from 'node:fs';
import path from 'node:path';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import ModelConfigPanel from '../ModelConfigPanel';
import { testModelConfigNow } from '../services/modelConfigService';

const PANEL_SOURCE = fs.readFileSync(path.resolve(__dirname, '../ModelConfigPanel.tsx'), 'utf8');

const SELECT_PROJECT_MESSAGE = 'Select a project in the top bar before configuring models.';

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
  currentProject: null as { id: string; name: string } | null,
  navigate: vi.fn(),
};

vi.mock('../store/useAppStore', () => ({
  useAppStore: () => storeStub,
}));

// The probe is doubled so no test can ever reach the network.
vi.mock('../services/modelConfigService', () => ({
  testModelConfigNow: vi.fn(),
}));

// Saved-config cards are out of scope (and carry a pre-existing bad relative
// import that only the build resolver forgives).
vi.mock('../model-config/ModelConfigCard', () => ({
  ModelConfigCard: () => <div data-testid="stub-model-config-card" />,
}));

/** Slice of source belonging to one handler, so ordering can be asserted. */
const bodyOf = (declaration: string, nextDeclaration: string): string => {
  const start = PANEL_SOURCE.indexOf(declaration);
  const end = PANEL_SOURCE.indexOf(nextDeclaration, start + declaration.length);
  expect(start, `handler ${declaration} disappeared`).toBeGreaterThan(-1);
  expect(end, `terminator ${nextDeclaration} disappeared`).toBeGreaterThan(-1);
  return PANEL_SOURCE.slice(start, end);
};

beforeEach(() => {
  vi.clearAllMocks();
  storeStub.currentProject = null;
});

describe('there is no placeholder project id left to send', () => {
  it('ships no stand-in project anywhere in the wizard', () => {
    expect(PANEL_SOURCE).not.toContain("'default-project'");
    expect(PANEL_SOURCE).not.toMatch(/projectId\s*(\|\||\?\?)\s*'[^']+'/);
  });

  it('starts the form EMPTY when no project is known', () => {
    expect(PANEL_SOURCE).toContain("projectId: projectId || '',");
  });
});

describe('a missing project is NAMED, not disguised as a permissions error', () => {
  it('states the cause and the control that fixes it', () => {
    expect(PANEL_SOURCE).toContain(SELECT_PROJECT_MESSAGE);
    expect(PANEL_SOURCE).toContain('Use the project dropdown in the top bar');
    expect(PANEL_SOURCE).toContain('Projects scope every model configuration');
  });

  it('guards TEST CONNECTION before it spends a request', () => {
    const body = bodyOf('const handleTestConnection = async () => {', 'const handleSaveConfig');

    expect(body).toContain('if (!formData.projectId)');
    expect(body.indexOf("if (!formData.projectId)")).toBeLessThan(body.indexOf("setTestStatus('testing')"));
    expect(body.indexOf("if (!formData.projectId)")).toBeLessThan(body.indexOf('testModelConfigNow('));
    expect(body).toContain("setTestStatus('failure')");
  });

  it('guards SAVE before it posts to a project-scoped endpoint', () => {
    const body = bodyOf('const handleSaveConfig = async () => {', 'const closeModal');

    expect(body).toContain('if (!formData.projectId)');
    expect(body.indexOf("if (!formData.projectId)")).toBeLessThan(body.indexOf('createModelConfig('));
    expect(body).toContain("setTestStatus('failure')");
  });

  it('keeps the panel-level no-project screen (its callers depend on it)', () => {
    expect(PANEL_SOURCE).toContain('if (!projectId) {');
    expect(PANEL_SOURCE).toContain('No Project Selected');
  });
});

describe('choosing a project while the wizard is open repairs the form', () => {
  it('re-syncs the form from the current project without a reopen', () => {
    const effectStart = PANEL_SOURCE.indexOf('SYNC WHILE OPEN');
    expect(effectStart, 'the wizard does not follow the top-bar selection').toBeGreaterThan(-1);

    const effectBody = PANEL_SOURCE.slice(effectStart, PANEL_SOURCE.indexOf('}, [', effectStart));
    expect(effectBody).toContain('if (!showModal) return;');
    expect(effectBody).toContain('projectId');
    expect(PANEL_SOURCE).toMatch(/\}, \[projectId, showModal\]\);/);
  });
});

describe('proved at runtime, not only in the source text', () => {
  it('sends the project the TOP BAR holds when it changed while the wizard was open', async () => {
    const probe = vi.mocked(testModelConfigNow);
    probe.mockResolvedValue({ success: true, message: 'Connection verified (1 ms)' });
    storeStub.currentProject = { id: 'proj-1', name: 'Atlas Infra' };

    const user = userEvent.setup();
    const { rerender } = render(<ModelConfigPanel />);
    await user.click(screen.getByTestId('add-model-config-button'));
    await user.click(
      screen.getByLabelText('Select Custom / OpenAI-Compatible as your AI provider')
    );
    await user.type(screen.getByTestId('model-base-url-input'), 'https://llm.internal/v1');
    const modelName = screen.getByTestId('model-custom-name-input');
    await user.clear(modelName);
    await user.type(modelName, 'meta-llama/Llama-3.1-70B');
    await user.type(screen.getByLabelText(/^API Key for /i), 'sk-real-key');

    // The user picks ANOTHER project while the wizard is still on screen.
    storeStub.currentProject = { id: 'proj-2', name: 'Second Project' };
    rerender(<ModelConfigPanel />);

    await user.click(screen.getByTestId('model-test-connection-button'));
    await waitFor(() => expect(probe).toHaveBeenCalledTimes(1));
    expect(probe.mock.calls[0][1]).toBe('proj-2');

    await user.click(screen.getByRole('button', { name: /Save Configuration/ }));
    await waitFor(() => expect(storeStub.createModelConfig).toHaveBeenCalledTimes(1));
    expect(storeStub.createModelConfig.mock.calls[0][0]).toMatchObject({ projectId: 'proj-2' });
  });
});

describe('reachable through a real render', () => {
  it('offers no configuration flow at all until a project exists', () => {
    render(<ModelConfigPanel />);

    expect(screen.getByText('No Project Selected')).toBeInTheDocument();
    expect(screen.queryByTestId('add-model-config-button')).not.toBeInTheDocument();
    expect(storeStub.createModelConfig).not.toHaveBeenCalled();
  });

  it('opens the wizard again once a project is selected', () => {
    storeStub.currentProject = { id: 'proj-1', name: 'Atlas Infra' };

    render(<ModelConfigPanel />);

    expect(screen.getByTestId('add-model-config-button')).toBeInTheDocument();
  });
});
