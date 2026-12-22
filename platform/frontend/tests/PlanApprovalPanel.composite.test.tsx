// SPDX-License-Identifier: MPL-2.0
/**
 * One-click composite plan approval card — PlanApprovalPanel renders the CM
 * dry-run half (ConfigPreviewPanel) for composite envelopes and stamps BOTH
 * halves from a single Approve click. Mocking pattern copied from
 * tests/GeneratorUI.planGate.test.tsx (getTofuPlan spy over the service).
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import PlanApprovalPanel from '../pipeline/PlanApprovalPanel';

const planMocks = vi.hoisted(() => ({
  getTofuPlan: vi.fn(),
}));

vi.mock('../services/tofuPlanService', () => ({
  __esModule: true,
  getTofuPlan: planMocks.getTofuPlan,
}));

const SUMMARY = { add: 1, change: 0, destroy: 0, no_op: 0, read: 0, total: 1 };
const PLAN_SHA = 'a'.repeat(64);

const HONEST_PREVIEW = {
  status: 'sim_disabled' as const,
  detail: "cm sandbox disabled for project 'p1' (set projects.cm_sim_enabled=true)",
  tool: 'ansible',
  sha256: 'q'.repeat(64),
};

const COMPOSITE_RESPONSE = {
  session_id: 'sess-1',
  review_mode: 'composite' as const,
  plan: null,
  resource_summary: SUMMARY,
  plan_sha256: PLAN_SHA,
  approved: false,
  approval: null,
  artifacts: {},
  config_preview: HONEST_PREVIEW,
};

const LEGACY_RESPONSE = {
  session_id: 'sess-1',
  plan: null,
  resource_summary: SUMMARY,
  plan_sha256: PLAN_SHA,
  approved: false,
  approval: null,
  artifacts: {},
};

const approveBtn = (): HTMLElement =>
  screen.getByRole('button', { name: /Approve Plan & Continue/i });

describe('PlanApprovalPanel — composite envelopes', () => {
  beforeEach(() => {
    planMocks.getTofuPlan.mockReset();
  });

  it('renders the honest preview AND the infra summary; one click approves', async () => {
    planMocks.getTofuPlan.mockResolvedValue(COMPOSITE_RESPONSE);
    const onApprove = vi.fn();
    render(<PlanApprovalPanel sessionId="sess-1" onApprove={onApprove} onAbort={vi.fn()} />);

    await waitFor(() => expect(screen.getByTestId('config-preview-panel')).toBeInTheDocument());
    // The honest sim_disabled block IS the config-half review content...
    expect(screen.getByTestId('config-preview-honest-sim_disabled')).toBeInTheDocument();
    // ...beside the infra summary + sha (both halves visible at once).
    expect(screen.getByTestId('plan-summary')).toBeInTheDocument();
    expect(screen.getByTestId('plan-sha')).toBeInTheDocument();

    // Approve is enabled once loaded; ONE click fires the parent handler once.
    expect(approveBtn()).toBeEnabled();
    fireEvent.click(approveBtn());
    expect(onApprove).toHaveBeenCalledTimes(1);
  });

  it('Re-run regenerates via getTofuPlan(sessionId, {force:true}) and reflects the result', async () => {
    const regenerated = {
      ...COMPOSITE_RESPONSE,
      config_preview: {
        status: 'error' as const,
        detail: 'TimeoutError: sandbox spawn exceeded budget',
        tool: 'ansible',
        sha256: 'e'.repeat(64),
      },
    };
    planMocks.getTofuPlan.mockResolvedValueOnce(COMPOSITE_RESPONSE);
    planMocks.getTofuPlan.mockResolvedValueOnce(regenerated);
    render(<PlanApprovalPanel sessionId="sess-1" onApprove={vi.fn()} onAbort={vi.fn()} />);

    await waitFor(() =>
      expect(screen.getByTestId('config-preview-honest-sim_disabled')).toBeInTheDocument()
    );
    fireEvent.click(screen.getByTestId('config-preview-regenerate'));

    await waitFor(() =>
      expect(planMocks.getTofuPlan).toHaveBeenLastCalledWith('sess-1', { force: true })
    );
    // Panel reflects the second response.
    await waitFor(() =>
      expect(screen.getByTestId('config-preview-honest-error')).toBeInTheDocument()
    );
    expect(screen.queryByTestId('config-preview-honest-sim_disabled')).not.toBeInTheDocument();
  });

  it('keeps Approve DISABLED while the plan is loading (early-click race)', async () => {
    let resolvePlan: (value: typeof COMPOSITE_RESPONSE) => void = () => undefined;
    planMocks.getTofuPlan.mockReturnValue(
      new Promise((resolve) => {
        resolvePlan = resolve;
      })
    );
    render(<PlanApprovalPanel sessionId="sess-1" onApprove={vi.fn()} onAbort={vi.fn()} />);

    expect(approveBtn()).toBeDisabled();
    resolvePlan(COMPOSITE_RESPONSE);
    await waitFor(() => expect(approveBtn()).toBeEnabled());
  });

  it('legacy envelopes render exactly as today (no config-preview panel)', async () => {
    planMocks.getTofuPlan.mockResolvedValue(LEGACY_RESPONSE);
    render(<PlanApprovalPanel sessionId="sess-1" onApprove={vi.fn()} onAbort={vi.fn()} />);

    await waitFor(() => expect(screen.getByTestId('plan-summary')).toBeInTheDocument());
    expect(screen.queryByTestId('config-preview-panel')).toBeNull();
    expect(screen.getByTestId('plan-sha').textContent).toContain(PLAN_SHA.slice(0, 12));
    expect(approveBtn()).toBeEnabled();
  });
});
