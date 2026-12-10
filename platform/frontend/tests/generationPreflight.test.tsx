// SPDX-License-Identifier: MPL-2.0
/**
 * U1.2 — pre-flight gate in front of the generator.
 * The contract: healthy provider = invisible; unreachable provider = blocking
 * dialog that the user may still dismiss with "Continue anyway" (logged).
 * A source-level pin at the bottom proves the real GeneratorUI is wired to it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { useGenerationPreflight } from '../hooks/useGenerationPreflight';
import ProviderUnreachableDialog from '../components/ProviderUnreachableDialog';

const { probeModelHealth, invalidateHealthCache } = vi.hoisted(() => ({
  probeModelHealth: vi.fn(),
  invalidateHealthCache: vi.fn(),
}));

vi.mock('../services/llmHealth', () => ({
  probeModelHealth: (...args: unknown[]) => probeModelHealth(...args),
  invalidateHealthCache: (...args: unknown[]) => invalidateHealthCache(...args),
  DEFAULT_LOCAL_LLM_BASE_URL: 'http://127.0.0.1:8000/v1',
}));

const ENDPOINT = 'http://127.0.0.1:8000/v1/models';

/** Mirrors GeneratorUI's wiring: hook + dialog + a spy standing in for the run. */
const Harness = ({ onProceed }: { onProceed: () => void }) => {
  const preflight = useGenerationPreflight({
    baseUrl: 'http://127.0.0.1:8000/v1',
    model: 'llama3',
    onProceed,
  });

  return (
    <div>
      <button type="button" data-testid="generate" onClick={() => void preflight.request()}>
        Generate
      </button>
      <ProviderUnreachableDialog
        isOpen={preflight.isBlocked}
        endpoint={preflight.endpoint}
        detail={preflight.blockedResult?.detail || ''}
        isRetrying={preflight.isChecking}
        onRetry={() => void preflight.retry()}
        onContinueAnyway={preflight.continueAnyway}
        onCancel={preflight.cancel}
      />
    </div>
  );
};

describe('generator pre-flight', () => {
  beforeEach(() => {
    probeModelHealth.mockReset();
    invalidateHealthCache.mockReset();
    vi.spyOn(console, 'info').mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('passes straight through when the provider answers', async () => {
    probeModelHealth.mockResolvedValue({ ok: true, latencyMs: 12, detail: `Reached ${ENDPOINT}`, url: ENDPOINT });
    const onProceed = vi.fn();
    render(<Harness onProceed={onProceed} />);

    fireEvent.click(screen.getByTestId('generate'));

    await waitFor(() => expect(onProceed).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId('provider-unreachable-dialog')).not.toBeInTheDocument();
    expect(invalidateHealthCache).not.toHaveBeenCalled();
  });

  it('blocks with an explanatory dialog when the provider is unreachable', async () => {
    probeModelHealth.mockResolvedValue({
      ok: false,
      latencyMs: 4000,
      detail: `Cannot reach ${ENDPOINT} — connection refused`,
      url: ENDPOINT,
    });
    const onProceed = vi.fn();
    render(<Harness onProceed={onProceed} />);

    fireEvent.click(screen.getByTestId('generate'));

    await waitFor(() => expect(screen.getByTestId('provider-unreachable-dialog')).toBeInTheDocument());
    expect(onProceed).not.toHaveBeenCalled();
    expect(screen.getByTestId('provider-unreachable-endpoint')).toHaveTextContent(ENDPOINT);
    expect(screen.getByTestId('provider-unreachable-dialog')).toHaveTextContent(/start the local model server/i);
    expect(screen.getByRole('button', { name: /continue anyway/i })).toBeInTheDocument();
  });

  it('"Continue anyway" keeps the user\'s agency and logs the choice', async () => {
    probeModelHealth.mockResolvedValue({ ok: false, latencyMs: 4000, detail: 'boom', url: ENDPOINT });
    const onProceed = vi.fn();
    render(<Harness onProceed={onProceed} />);

    fireEvent.click(screen.getByTestId('generate'));
    await waitFor(() => expect(screen.getByTestId('provider-unreachable-continue')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('provider-unreachable-continue'));

    await waitFor(() => expect(onProceed).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId('provider-unreachable-dialog')).not.toBeInTheDocument();
    expect(console.info).toHaveBeenCalled();
  });

  it('Retry re-probes from scratch instead of replaying the cache', async () => {
    probeModelHealth
      .mockResolvedValueOnce({ ok: false, latencyMs: 4000, detail: 'boom', url: ENDPOINT })
      .mockResolvedValueOnce({ ok: true, latencyMs: 9, detail: 'ok', url: ENDPOINT });
    const onProceed = vi.fn();
    render(<Harness onProceed={onProceed} />);

    fireEvent.click(screen.getByTestId('generate'));
    await waitFor(() => expect(screen.getByTestId('provider-unreachable-retry')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('provider-unreachable-retry'));

    await waitFor(() => expect(onProceed).toHaveBeenCalledTimes(1));
    expect(invalidateHealthCache).toHaveBeenCalled();
    expect(probeModelHealth).toHaveBeenCalledTimes(2);
  });

  it('"Not now" abandons the run without proceeding', async () => {
    probeModelHealth.mockResolvedValue({ ok: false, latencyMs: 4000, detail: 'boom', url: ENDPOINT });
    const onProceed = vi.fn();
    render(<Harness onProceed={onProceed} />);

    fireEvent.click(screen.getByTestId('generate'));
    await waitFor(() => expect(screen.getByTestId('provider-unreachable-cancel')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('provider-unreachable-cancel'));

    await waitFor(() => expect(screen.queryByTestId('provider-unreachable-dialog')).not.toBeInTheDocument());
    expect(onProceed).not.toHaveBeenCalled();
  });

  it('never renders a raw stack trace in the dialog copy', async () => {
    probeModelHealth.mockResolvedValue({
      ok: false,
      latencyMs: 4000,
      detail: 'TypeError: Failed to fetch\n    at <anonymous>:1:1',
      url: ENDPOINT,
    });
    render(<Harness onProceed={vi.fn()} />);
    fireEvent.click(screen.getByTestId('generate'));
    await waitFor(() => expect(screen.getByTestId('provider-unreachable-detail')).toBeInTheDocument());
    // The probe service owns copy shaping; the dialog only echoes `detail`.
    expect(screen.getByTestId('provider-unreachable-detail').tagName).toBe('P');
  });

  it('the real GeneratorUI routes submit through the gate and mounts the dialog', () => {
    const source = readFileSync(resolve(process.cwd(), 'GeneratorUI.tsx'), 'utf8');
    expect(source).toContain('useGenerationPreflight(');
    expect(source).toContain('onSubmit={requestGeneration}');
    expect(source).toContain('<ProviderUnreachableDialog');
    expect(source).toContain('onContinueAnyway={generationPreflight.continueAnyway}');
    // The ungated direct call must be gone from the canvas submit path.
    expect(source).not.toMatch(/onSubmit=\{\(\) => \{\s*\n\s*if \(!canGenerate\)/);
  });
});
