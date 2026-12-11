// SPDX-License-Identifier: MPL-2.0
/**
 * P3.1 \u2014 GeneratorUI entry-mode links.
 *
 * The row offers Prompt (the CURRENT surface, aria-current) plus Recipes /
 * Architect / Import, which lost their sidebar entries in P2.1 but keep their
 * routes (/recipes, /architect, /import). The buttons must navigate through
 * `navigateInternal` (router bridge), NOT <Link>/useNavigate \u2014 the sibling
 * GeneratorUI suites render this component with NO Router and must stay green.
 * Navigation is observed by swapping the bridge's fallback navigator.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import GeneratorUI from '../GeneratorUI';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { CloudProvider } from '../types';
import { setFallbackNavigator } from '../lib/routerBridge';

const PROJECT_ID = 'proj-1';
const LOCAL_MODEL = 'ollama-llama3';

// ---------------------------------------------------------------------------
// Harnesses/mocks \u2014 same shape as GeneratorUI.sessionBinding.test.tsx so the
// full component mounts cleanly without any Router wrapper.
// ---------------------------------------------------------------------------

const geminiMocks = vi.hoisted(() => ({
  startGeneration: vi.fn(),
  pollGenerationStatus: vi.fn(),
  downloadProject: vi.fn(),
  submitClarifyAnswer: vi.fn(),
}));

vi.mock('../services/geminiService', () => ({
  __esModule: true,
  startGeneration: geminiMocks.startGeneration,
  pollGenerationStatus: geminiMocks.pollGenerationStatus,
  downloadProject: geminiMocks.downloadProject,
  submitClarifyAnswer: geminiMocks.submitClarifyAnswer,
}));

vi.mock('../hooks/usePipelineWebSocket', () => ({
  __esModule: true,
  usePipelineWebSocket: (_pipelineId: string | null) => ({
    status: 'pending',
    pipelineState: 'IDLE',
    rawStatus: '',
    logs: [],
    setLogs: vi.fn(),
    connected: false,
    isHumanReview: false,
    humanReviewReason: null,
    clarifyQuestions: null,
    setClarifyQuestions: vi.fn(),
    clarifyOptions: undefined,
    setClarifyOptions: vi.fn(),
    refinedSpec: undefined,
    setRefinedSpec: vi.fn(),
    subscribe: vi.fn(),
    unsubscribe: vi.fn(),
    generatedCode: null,
    error: null,
  }),
}));

vi.mock('../ui/MonacoWorkspacePanel', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => createElement('div', { 'data-testid': 'workspace-panel-stub' }),
  };
});

vi.mock('../ui/AiChatPromptBar', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => createElement('div', { 'data-testid': 'prompt-bar' }),
  };
});

vi.mock('../pipeline/PromptCanvas', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: () => createElement('div', { 'data-testid': 'prompt-canvas-stub' }),
  };
});

// ---------------------------------------------------------------------------
// Suite
// ---------------------------------------------------------------------------

describe('GeneratorUI entry modes (P3.1)', () => {
  const captured: string[] = [];

  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test.jwt.token');

    // Benign 200 for the incidental endpoints (/api/git-repositories/*, /api/model-configs/*).
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: unknown) => ({
        ok: true,
        status: 200,
        json: async () => ({}),
        text: async () => '',
      }))
    );

    geminiMocks.startGeneration.mockReset();
    geminiMocks.pollGenerationStatus.mockReset();
    geminiMocks.downloadProject.mockReset();
    geminiMocks.submitClarifyAnswer.mockReset();

    // Seed the stores BEFORE render: no currentProjectId \u21d2 "No project selected" early return.
    useProjectStore.setState({ currentProjectId: PROJECT_ID });
    useAppStore.setState({
      generatorConfig: { model: LOCAL_MODEL, provider: CloudProvider.AWS },
      modelConfigs: [],
      lastGenerationMetadata: null,
    });

    captured.length = 0;
    setFallbackNavigator((path) => captured.push(path));
  });

  afterEach(() => {
    setFallbackNavigator(null);
    vi.unstubAllGlobals();
  });

  const mountGenerator = () => render(<GeneratorUI />);

  it('all four entry modes render together under generator-entry-modes', () => {
    mountGenerator();
    expect(screen.getByTestId('generator-entry-modes')).toBeInTheDocument();
    expect(screen.getByTestId('generator-entry-prompt')).toBeInTheDocument();
    expect(screen.getByTestId('generator-entry-recipes')).toBeInTheDocument();
    expect(screen.getByTestId('generator-entry-architect')).toBeInTheDocument();
    expect(screen.getByTestId('generator-entry-import')).toBeInTheDocument();
  });

  it('clicking Recipes SPA-navigates to /recipes', async () => {
    const user = userEvent.setup();
    mountGenerator();
    await user.click(screen.getByTestId('generator-entry-recipes'));
    expect(captured).toContain('/recipes');
  });

  it('clicking Architect SPA-navigates to /architect', async () => {
    const user = userEvent.setup();
    mountGenerator();
    await user.click(screen.getByTestId('generator-entry-architect'));
    expect(captured).toContain('/architect');
  });

  it('clicking Import SPA-navigates to /import', async () => {
    const user = userEvent.setup();
    mountGenerator();
    await user.click(screen.getByTestId('generator-entry-import'));
    expect(captured).toContain('/import');
  });

  it('marks Prompt as the current surface \u2014 not a button or link', () => {
    mountGenerator();
    const prompt = screen.getByTestId('generator-entry-prompt');
    expect(prompt).toHaveAttribute('aria-current', 'page');
    expect(prompt.tagName).not.toBe('BUTTON');
    expect(prompt.tagName).not.toBe('A');
  });
});
