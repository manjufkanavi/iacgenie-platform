// SPDX-License-Identifier: MPL-2.0
/**
 * P0.4 FIX A — the pill never contradicts itself again.
 * Core invariant under test: ZERO probes when no model config exists;
 * the probe (with the config's base_url) fires only once a config does.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import ModelHealthPill from '../components/ModelHealthPill';
import { useAppStore } from '../store/useAppStore';
import { modelConfigService } from '../services/modelConfigService';
import { probeModelHealth } from '../services/llmHealth';

vi.mock('../services/modelConfigService', () => ({
  modelConfigService: { listModelConfigs: vi.fn() },
}));
vi.mock('../services/llmHealth', () => ({
  DEFAULT_LOCAL_LLM_BASE_URL: 'http://127.0.0.1:8000/v1',
  probeModelHealth: vi.fn(),
}));

const ONE_CONFIG = [
  {
    id: 'cfg-1',
    projectId: 'proj-1',
    provider: 'openai',
    model_name: 'gpt-test',
    base_url: 'https://provider.example.com/v1',
    api_key: 'sk-test',
    max_tokens: 100,
    temperature: 0,
  },
] as any[];

function renderPill(props: React.ComponentProps<typeof ModelHealthPill> = {}) {
  return render(
    <MemoryRouter initialEntries={['/dashboard']}>
      <Routes>
        <Route path="/dashboard" element={<ModelHealthPill {...props} />} />
        <Route path="/settings/model-config" element={<div data-testid="model-config-page" />} />
      </Routes>
    </MemoryRouter>,
  );
}

async function expectProbeNeverFires() {
  // Let every pending effect/microtask settle before asserting "never".
  await waitFor(() => {
    const pill = screen.getByTestId('model-health-pill');
    const state = pill.getAttribute('data-config-state');
    expect(state).toBeTruthy();
    expect(['no-project', 'none', 'error']).toContain(state);
  });
  expect(probeModelHealth).not.toHaveBeenCalled();
}

beforeEach(() => {
  vi.clearAllMocks();
  useAppStore.setState({ currentProject: null, modelConfigs: [] });
});

describe('ModelHealthPill config-state machine (P0.4)', () => {
  it('(1) no project: no probe, grey dot, "No model" label', async () => {
    useAppStore.setState({ currentProject: null });
    renderPill();

    await expectProbeNeverFires();
    expect(modelConfigService.listModelConfigs).not.toHaveBeenCalled();
    expect(screen.getByTestId('model-health-dot')).toHaveAttribute('data-health', 'unknown');
    expect(screen.getByRole('button', { name: /AI model health: not configured/u })).toBeInTheDocument();
    expect(screen.getByText('No model')).toBeInTheDocument();
  });

  it('(2) project with zero configs: no probe, "No model" label', async () => {
    useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Atlas' } as any });
    (modelConfigService.listModelConfigs as any).mockResolvedValue([]);
    renderPill();

    await waitFor(() =>
      expect(screen.getByTestId('model-health-pill')).toHaveAttribute('data-config-state', 'none'),
    );
    expect(modelConfigService.listModelConfigs).toHaveBeenCalledWith('proj-1');
    expect(probeModelHealth).not.toHaveBeenCalled();
    expect(screen.getByText('No model')).toBeInTheDocument();
    expect(screen.getByTestId('model-health-dot')).toHaveAttribute('data-health', 'unknown');
  });

  it('(3) project with one config: probes the config base_url, green on ok:true', async () => {
    useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Atlas' } as any });
    (modelConfigService.listModelConfigs as any).mockResolvedValue(ONE_CONFIG);
    (probeModelHealth as any).mockResolvedValue({ ok: true, latencyMs: 12, detail: 'Reached' });
    renderPill();

    await waitFor(() => expect(probeModelHealth).toHaveBeenCalled());
    expect(probeModelHealth).toHaveBeenCalledWith('https://provider.example.com/v1', 'gpt-test');
    await waitFor(() =>
      expect(screen.getByTestId('model-health-dot')).toHaveAttribute('data-health', 'ok'),
    );
    expect(screen.getByText('gpt-test')).toBeInTheDocument();
    // Best-effort mirror into the store for other consumers.
    expect(useAppStore.getState().modelConfigs).toEqual(ONE_CONFIG);
  });

  it('(4) probe ok:false renders the red dot', async () => {
    useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Atlas' } as any });
    (modelConfigService.listModelConfigs as any).mockResolvedValue(ONE_CONFIG);
    (probeModelHealth as any).mockResolvedValue({ ok: false, latencyMs: null, detail: 'Unreachable' });
    renderPill();

    await waitFor(() =>
      expect(screen.getByTestId('model-health-dot')).toHaveAttribute('data-health', 'unreachable'),
    );
    expect(screen.getByRole('button', { name: /AI model health: unreachable/u })).toBeInTheDocument();
  });

  it('(5) click navigates to /settings/model-config', async () => {
    const user = userEvent.setup();
    useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Atlas' } as any });
    (modelConfigService.listModelConfigs as any).mockResolvedValue([]);
    renderPill();

    await screen.findByText('No model');
    await user.click(screen.getByTestId('model-health-pill'));
    expect(await screen.findByTestId('model-config-page')).toBeInTheDocument();
  });

  it('(6) configs fetch rejects: no probe, grey dot (never claim health without knowing)', async () => {
    useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Atlas' } as any });
    (modelConfigService.listModelConfigs as any).mockRejectedValue(new Error('boom'));
    renderPill();

    await waitFor(() =>
      expect(screen.getByTestId('model-health-pill')).toHaveAttribute('data-config-state', 'error'),
    );
    expect(probeModelHealth).not.toHaveBeenCalled();
    expect(screen.getByTestId('model-health-dot')).toHaveAttribute('data-health', 'unknown');
    expect(screen.getByText('No model')).toBeInTheDocument();
  });
});

describe('ModelHealthPill hideWhenHealthy (UX7 alert-only mode)', () => {
  it('(7) hideWhenHealthy + probe ok:true paints nothing', async () => {
    useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Atlas' } as any });
    (modelConfigService.listModelConfigs as any).mockResolvedValue(ONE_CONFIG);
    (probeModelHealth as any).mockResolvedValue({ ok: true, latencyMs: 12, detail: 'Reached' });
    renderPill({ hideWhenHealthy: true });

    // The config fetch + probe still run (component stays mounted)...
    await waitFor(() => expect(probeModelHealth).toHaveBeenCalled());
    // ...but once health is 'ok' the pill paints nothing.
    await waitFor(() => expect(screen.queryByTestId('model-health-pill')).not.toBeInTheDocument());
  });

  it('(8) hideWhenHealthy + probe ok:false renders the alert pill (unreachable)', async () => {
    useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Atlas' } as any });
    (modelConfigService.listModelConfigs as any).mockResolvedValue(ONE_CONFIG);
    (probeModelHealth as any).mockResolvedValue({ ok: false, latencyMs: null, detail: 'Unreachable' });
    renderPill({ hideWhenHealthy: true });

    await waitFor(() => expect(probeModelHealth).toHaveBeenCalled());
    const pill = await screen.findByTestId('model-health-pill');
    expect(pill).toHaveAttribute('data-health', 'unreachable');
  });
});
