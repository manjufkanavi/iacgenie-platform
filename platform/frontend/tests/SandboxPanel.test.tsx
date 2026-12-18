// SPDX-License-Identifier: MPL-2.0
/**
 * Kanban t_fbe99a95 — SandboxPanel operations surface.
 *
 * The service module is a hoisted double (no fetch, no network), mirroring
 * `CmSettingsPanel.test.tsx`. Assertions cover the honesty contract and the
 * four-endpoint wiring:
 *
 *   1. the SIMULATED badge renders unconditionally,
 *   2. Deploy & Verify POSTs with node_count and renders converge/verify badges
 *      plus the output tail on success,
 *   3. a 409 SANDBOX_DISABLED refusal shows an actionable hint + toast,
 *   4. Teardown All calls DELETE (no session_id) and refreshes status,
 *   5. status hydration on mount renders the container rows.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import SandboxPanel from '../components/SandboxPanel';
// Resolves to the hoisted mock above — same class the component instanceof-checks.
import { CmSandboxError } from '../services/cmSandboxService';

const PROJECT_ID = 'proj-sandbox-1';

const sandbox = vi.hoisted(() => ({
  deploy: vi.fn(),
  status: vi.fn(),
  teardown: vi.fn(),
  logs: vi.fn(),
}));

vi.mock('../services/cmSandboxService', () => {
  class CmSandboxError extends Error {
    readonly status: number;
    readonly code: string;
    constructor(message: string, status: number, code: string) {
      super(message);
      this.name = 'CmSandboxError';
      this.status = status;
      this.code = code;
    }
  }
  return {
    __esModule: true,
    CmSandboxError,
    cmSandboxService: {
      deploy: (...args: unknown[]) => sandbox.deploy(...args),
      status: (...args: unknown[]) => sandbox.status(...args),
      teardown: (...args: unknown[]) => sandbox.teardown(...args),
      logs: (...args: unknown[]) => sandbox.logs(...args),
    },
    default: {
      deploy: (...args: unknown[]) => sandbox.deploy(...args),
      status: (...args: unknown[]) => sandbox.status(...args),
      teardown: (...args: unknown[]) => sandbox.teardown(...args),
      logs: (...args: unknown[]) => sandbox.logs(...args),
    },
  };
});

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

const EMPTY_STATUS = {
  policy: { enabled: true, profile: 'container-native', cm_tool: 'ansible', node_count: 2, image: null },
  containers: [],
  last_run: null,
  sim: true,
  watermark: 'SIMULATED - throwaway sandbox containers, not real nodes',
};

const STATUS_WITH_CONTAINERS = {
  ...EMPTY_STATUS,
  containers: [
    { name: 'sandbox-node-1', image: 'ansible-runner:latest', status: 'Up 2 minutes' },
    { name: 'sandbox-node-2', image: 'ansible-runner:2.16', status: 'Up 1 minute' },
  ],
  last_run: { id: 'run-1', status: 'succeeded', exit_code: 0, created_at: '2026-12-10T00:00:00Z' },
};

const DEPLOY_OK = {
  run_id: 'run-9',
  session_id: 'sandbox-proj-sandbox-1-abcd1234',
  containers: ['sandbox-node-1', 'sandbox-node-2'],
  converge: { exit_code: 0, timed_out: false, output_tail: 'PLAY RECAP\nok=3 changed=1' },
  verify: { exit_code: 0, timed_out: false, output_tail: 'verification passed' },
  report: { profile: 'container-native', fidelity: 'high', mutates: true, node_count: 2 },
  sim: true,
  watermark: 'SIMULATED - throwaway sandbox containers, not real nodes',
};

describe('SandboxPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sandbox.status.mockResolvedValue(EMPTY_STATUS);
    sandbox.logs.mockResolvedValue({
      run_id: 'run-1',
      status: 'succeeded',
      exit_code: 0,
      log_tail: 'converge ok',
      sim: true,
      watermark: EMPTY_STATUS.watermark,
    });
    sandbox.deploy.mockResolvedValue(DEPLOY_OK);
    sandbox.teardown.mockResolvedValue({
      removed: 2,
      sim: true,
      watermark: EMPTY_STATUS.watermark,
    });
  });

  it('always renders the SIMULATED badge', async () => {
    render(<SandboxPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('sandbox-panel')).toBeInTheDocument());
    const badge = screen.getByTestId('sandbox-simulated-badge');
    expect(badge).toBeInTheDocument();
    expect(badge.textContent?.toLowerCase()).toContain('simulated');
  });

  it('deploy posts node_count and renders converge/verify badges + output tail', async () => {
    render(<SandboxPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(sandbox.status).toHaveBeenCalledWith(PROJECT_ID));

    const countInput = screen.getByTestId('sandbox-node-count');
    fireEvent.change(countInput, { target: { value: '3' } });
    fireEvent.click(screen.getByTestId('sandbox-deploy-btn'));

    await waitFor(() =>
      expect(sandbox.deploy).toHaveBeenCalledWith(PROJECT_ID, { node_count: 3 }),
    );

    await waitFor(() => expect(screen.getByTestId('sandbox-result')).toBeInTheDocument());
    expect(screen.getByTestId('sandbox-result-converge').textContent).toContain('converge exit 0');
    expect(screen.getByTestId('sandbox-result-verify').textContent).toContain('verify exit 0');
    // Fidelity tier from the report rides along.
    expect(screen.getByText(/fidelity: high/i)).toBeInTheDocument();
    // Output tail is visible (monospace pre), truncated-display helper aside.
    const tail = screen.getByTestId('sandbox-output-tail');
    expect(tail.textContent).toContain('PLAY RECAP');
    expect(tail.tagName).toBe('PRE');
  });

  it('shows an actionable hint when the backend refuses with SANDBOX_DISABLED', async () => {
    const { default: toast } = await import('react-hot-toast');
    sandbox.deploy.mockRejectedValue(
      new CmSandboxError('The deployment sandbox is not enabled for this project.', 409, 'SANDBOX_DISABLED'),
    );

    render(<SandboxPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getByTestId('sandbox-deploy-btn')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('sandbox-deploy-btn'));

    await waitFor(() => expect(screen.getByTestId('sandbox-hint')).toBeInTheDocument());
    expect(screen.getByTestId('sandbox-hint').textContent).toMatch(/enable the sandbox in settings/i);
    expect(toast.error).toHaveBeenCalled();
    // No result card is fabricated from a refusal.
    expect(screen.queryByTestId('sandbox-result')).not.toBeInTheDocument();
  });

  it('teardown calls DELETE without session_id and refreshes status', async () => {
    // Live containers up front so the teardown button is enabled.
    sandbox.status.mockResolvedValue(STATUS_WITH_CONTAINERS);
    render(<SandboxPanel projectId={PROJECT_ID} />);
    await waitFor(() => expect(screen.getAllByTestId('sandbox-container-row')).toHaveLength(2));

    fireEvent.click(screen.getByTestId('sandbox-teardown-btn'));

    await waitFor(() => expect(sandbox.teardown).toHaveBeenCalledWith(PROJECT_ID));
    // The second argument must be absent/undefined: sweep ALL sessions.
    const [, sessionId] = sandbox.teardown.mock.calls[0];
    expect(sessionId).toBeUndefined();
    // Status refreshed after teardown (mount read + post-teardown refresh).
    await waitFor(() => expect(sandbox.status).toHaveBeenCalledTimes(2));
  });

  it('hydrates container rows from status on mount', async () => {
    sandbox.status.mockResolvedValue(STATUS_WITH_CONTAINERS);
    render(<SandboxPanel projectId={PROJECT_ID} />);

    await waitFor(() => {
      const rows = screen.getAllByTestId('sandbox-container-row');
      expect(rows).toHaveLength(2);
    });
    expect(screen.getByText('sandbox-node-1')).toBeInTheDocument();
    expect(screen.getByText('ansible-runner:latest')).toBeInTheDocument();
    expect(screen.getByText('Up 2 minutes')).toBeInTheDocument();
    // Persisted last run summary + its log tail ride the same hydration.
    await waitFor(() => expect(screen.getByTestId('sandbox-last-run')).toBeInTheDocument());
    expect(sandbox.logs).toHaveBeenCalledWith(PROJECT_ID, 'run-1');
  });
});