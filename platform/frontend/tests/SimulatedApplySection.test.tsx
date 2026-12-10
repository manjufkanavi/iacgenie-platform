// SPDX-License-Identifier: MPL-2.0
/**
 * VFY-3.4 (C6) — cover for the SHARED simulated-apply components.
 *
 * Under test: `ui/SimulatedApplySection` (default) + `SimApplyConfirmModal` (named),
 * driven entirely through a mocked `services/simLifecycleService`. Doubling style is
 * cloned from tests/MonacoWorkspacePanel.tofuFlow.test.tsx (hoisted spies, jsdom,
 * spied react-hot-toast); nothing here talks to a network, a Floci instance or a
 * WebSocket — the mirror socket is replaced by an inert stub.
 *
 * Proven:
 *   1. the honesty watermark (token text + Floci/:4566 sentence) is always on screen,
 *   2. the confirm modal enumerates the REAL planned actions grouped by category, and
 *      tells the truth when no plan document exists,
 *   3. the post-apply checklist distinguishes FOUND / MISSING / derived resources,
 *   4. destroying flips the section to the torn-down, namespace-empty proof state,
 *   5. the auto-destroy countdown formats a live retention deadline,
 *   6. readOnly strips every writer (picker, enable/disable, materialize, re-verify,
 *      destroy, countdown) while keeping the read-outs,
 *   7. a failing policy read degrades to a calm inline note instead of crashing.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import SimulatedApplySection, { SimApplyConfirmModal } from '../ui/SimulatedApplySection';
import { SIM_WATERMARK_TOKEN } from '../ui/SimulatedWatermarkBadge';
import type { PlanDocument } from '../services/tofuPlanService';
import type { TofuStageResult } from '../hooks/useTofuStages';

const SID = 'vfysim-session-1';
const TOKEN = 'test.jwt.token';

// ---------------------------------------------------------------------------
// Service doubles (hoisted so the vi.mock factory below can reach them)
// ---------------------------------------------------------------------------

const svc = vi.hoisted(() => ({
  getSimPolicy: vi.fn(),
  listSimVariants: vi.fn(),
  materializeSimTemplate: vi.fn(),
  verifySimResources: vi.fn(),
  getSimStatus: vi.fn(),
  destroySimResources: vi.fn(),
  setSimPolicy: vi.fn(),
}));

vi.mock('../services/simLifecycleService', () => ({
  __esModule: true,
  getSimPolicy: (...args: unknown[]) => svc.getSimPolicy(...args),
  listSimVariants: (...args: unknown[]) => svc.listSimVariants(...args),
  materializeSimTemplate: (...args: unknown[]) => svc.materializeSimTemplate(...args),
  verifySimResources: (...args: unknown[]) => svc.verifySimResources(...args),
  getSimStatus: (...args: unknown[]) => svc.getSimStatus(...args),
  destroySimResources: (...args: unknown[]) => svc.destroySimResources(...args),
  setSimPolicy: (...args: unknown[]) => svc.setSimPolicy(...args),
  SimLifecycleError: class SimLifecycleError extends Error {
    readonly status: number;
    constructor(message: string, status: number) {
      super(message);
      this.name = 'SimLifecycleError';
      this.status = status;
    }
  },
  default: {},
}));

/** react-hot-toast spies — the section toasts, we only observe. */
const toastMock = vi.hoisted(() => {
  const success = vi.fn(() => '');
  const error = vi.fn(() => '');
  const loading = vi.fn(() => '');
  const dismiss = vi.fn();
  return { success, error, api: { success, error, loading, dismiss, custom: vi.fn(() => ''), remove: dismiss } };
});
vi.mock('react-hot-toast', () => ({ __esModule: true, default: toastMock.api }));

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const POLICY = {
  session_id: SID,
  sim_target: 'floci',
  sim_enabled: true,
  sim_profile_id: 'floci-native',
  report: null,
};

const VARIANTS = [
  { id: 'simple', description: 'one bucket, one table' },
  { id: 'moderate', description: 'a small workload' },
  { id: 'workshop', description: 'everything at once' },
];

/** Ground-truth checklist straight out of Floci (found / missing / derived). */
const CHECKLIST = {
  session_id: SID,
  endpoint: 'http://localhost:4566',
  checked_at: '2026-12-08T16:21:04Z',
  items: [
    { resource: 'aws_s3_bucket.assets', expected: 'assets', found: true },
    { resource: 'aws_dynamodb_table.users', expected: 'users', found: false },
    { resource: 'random_pet.prefix', expected: null, found: null, note: 'derived configuration resource' },
  ],
  total: 3,
  found_count: 1,
  missing_count: 1,
  all_found: false,
};

const TWO_HOURS_MS = 2 * 60 * 60 * 1000;

const retainedState = (offsetMs: number = TWO_HOURS_MS, verify: unknown = CHECKLIST) => ({
  schema_version: 1,
  session_id: SID,
  status: 'retained',
  applied_at: '2026-12-08T16:20:00Z',
  retention_hours: 24,
  destroy_due_at: new Date(Date.now() + offsetMs).toISOString(),
  verify,
  artifacts: [],
  destroy: null,
});

const ABSENCE_ALL_GONE = {
  checked_at: '2026-12-08T17:00:00Z',
  endpoint: 'http://localhost:4566',
  items: [
    { resource: 'aws_s3_bucket.assets', expected: 'assets', present: false },
    { resource: 'aws_dynamodb_table.users', expected: 'users', present: false },
    { resource: 'random_pet.prefix', expected: null, present: false },
  ],
  total: 3,
  remaining_count: 0,
  all_gone: true,
};

/** Two adds + one change — the confirm modal must enumerate exactly these. */
const PLAN_DOC: PlanDocument = {
  format_version: '1.2',
  terraform_version: '1.12.5',
  timestamp: '2026-12-08T16:02:58Z',
  planned_add: 2,
  planned_change: 1,
  planned_destroy: 0,
  resource_summary: { add: 2, change: 1, destroy: 0, no_op: 1, read: 0, total: 4 },
  resources_truncated: false,
  output_changes: 0,
  resources: [
    {
      address: 'aws_s3_bucket.assets',
      type: 'aws_s3_bucket',
      name: 'assets',
      provider_name: 'registry.opentofu.org/hashicorp/aws',
      mode: 'managed',
      actions: ['create'],
      category: 'add',
      attributes: { added: ['bucket'], removed: [], updated: [], unchanged: 0 },
    },
    {
      address: 'aws_dynamodb_table.users',
      type: 'aws_dynamodb_table',
      name: 'users',
      provider_name: 'registry.opentofu.org/hashicorp/aws',
      mode: 'managed',
      actions: ['create'],
      category: 'add',
      attributes: { added: ['name'], removed: [], updated: [], unchanged: 0 },
    },
    {
      address: 'aws_sqs_queue.jobs',
      type: 'aws_sqs_queue',
      name: 'jobs',
      provider_name: 'registry.opentofu.org/hashicorp/aws',
      mode: 'managed',
      actions: ['update'],
      category: 'change',
      attributes: { added: [], removed: [], updated: [], unchanged: 2 },
    },
  ],
};

const APPLIED_RESULT: TofuStageResult = {
  stage: 'apply',
  ok: true,
  exit_code: 0,
  stdout_tail: '',
  stderr_tail: '',
  session_id: SID,
  sim: {
    profile: 'floci-native',
    sim_target: 'floci',
    endpoint: 'http://localhost:4566',
    lifecycle: null,
  },
};

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** Drain the promise chains the mount effects kick off (no real timers involved). */
const flush = async (rounds = 4): Promise<void> => {
  for (let round = 0; round < rounds; round += 1) {
    // eslint-disable-next-line @typescript-eslint/require-await
    await act(async () => {
      await Promise.resolve();
    });
  }
};

/** Open the collapsible body (it starts folded while nothing has been applied). */
const expand = (): void => {
  fireEvent.click(screen.getByRole('button', { name: /simulated apply/i }));
};

/** Inert stand-in for the supplementary workflow mirror socket. */
class StubSocket {
  static instances: StubSocket[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: unknown) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;
  closed = false;
  url: string;
  constructor(url: string) {
    this.url = url;
    StubSocket.instances.push(this);
  }
  close(): void {
    this.closed = true;
  }
  send(_data: string): void {
    /* swallowed on purpose */
  }
}

// ---------------------------------------------------------------------------
// Suite
// ---------------------------------------------------------------------------

describe('SimulatedApplySection — shared simulated-apply surface (VFY-3.4)', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', TOKEN);
    vi.clearAllMocks();
    svc.getSimPolicy.mockResolvedValue(POLICY);
    svc.listSimVariants.mockResolvedValue(VARIANTS);
    svc.materializeSimTemplate.mockResolvedValue({ session_id: SID, variant: 'simple' });
    svc.verifySimResources.mockResolvedValue(CHECKLIST);
    svc.setSimPolicy.mockResolvedValue({ session_id: SID, updated: true, policy: {} });
    svc.getSimStatus.mockResolvedValue({ session_id: SID, status: 'none', state: null });
    svc.destroySimResources.mockResolvedValue({
      session_id: SID,
      status: 'destroyed',
      ok: true,
      resources_destroyed: 3,
      absence: ABSENCE_ALL_GONE,
    });
    StubSocket.instances = [];
    vi.stubGlobal('WebSocket', StubSocket);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('paints the SIMULATED watermark token and the Floci / no-real-cloud sentence', async () => {
    render(<SimulatedApplySection sessionId={SID} />);
    await flush();

    const section = screen.getByTestId('sim-section');
    expect(section).toHaveAttribute('aria-label', SIM_WATERMARK_TOKEN);

    const banner = screen.getByTestId('sim-watermark-banner');
    expect(banner.textContent).toContain(SIM_WATERMARK_TOKEN);
    expect(banner.textContent).toContain('Floci local AWS emulator (:4566)');
    expect(banner.textContent).toContain('No real cloud is touched.');
    expect(within(banner).getByTestId('sim-watermark-badge')).toBeInTheDocument();
  });

  it('reads the server-resolved policy and offers the profile picker (writers only)', async () => {
    render(<SimulatedApplySection sessionId={SID} />);
    await flush();
    expand();

    expect(svc.getSimPolicy).toHaveBeenCalledWith(SID);
    expect(svc.getSimStatus).toHaveBeenCalledWith(SID);
    expect(screen.getByTestId('sim-policy-line').textContent).toContain(
      'Server-resolved policy: target=floci · profile=floci-native · sim enabled=yes'
    );
    expect(screen.getByTestId('sim-profile-select')).toBeInTheDocument();
    expect(screen.getByTestId('sim-enable-btn')).toBeInTheDocument();
    expect(screen.getByTestId('sim-disable-btn')).toBeInTheDocument();
    expect(screen.getByTestId('sim-materialize-btn')).toBeInTheDocument();
    expect(svc.listSimVariants).toHaveBeenCalledWith(SID);
  });

  it('arms Floci from the picker and disarms back to none', async () => {
    render(<SimulatedApplySection sessionId={SID} />);
    await flush();
    expand();

    fireEvent.click(screen.getByTestId('sim-enable-btn'));
    await flush();
    expect(svc.setSimPolicy).toHaveBeenCalledWith(SID, { sim_target: 'floci', sim_profile_id: 'floci-native' });

    fireEvent.click(screen.getByTestId('sim-disable-btn'));
    await flush();
    expect(svc.setSimPolicy).toHaveBeenCalledWith(SID, { sim_target: 'none' });
  });

  describe('SimApplyConfirmModal', () => {
    it('groups the planned actions (2 adds + 1 change) and confirms on demand', () => {
      const onConfirmed = vi.fn();
      const onCancel = vi.fn();
      render(
        <SimApplyConfirmModal
          open
          sessionId={SID}
          planDoc={PLAN_DOC}
          profileLabel="floci-native"
          onConfirmed={onConfirmed}
          onCancel={onCancel}
        />
      );

      const modal = screen.getByTestId('sim-confirm-modal');
      expect(modal).toHaveAttribute('title', SIM_WATERMARK_TOKEN);
      expect(modal.textContent).toContain('Floci (local AWS emulator :4566)');

      const list = screen.getByTestId('sim-confirm-actions');
      expect(within(list).getByText('aws_s3_bucket.assets')).toBeInTheDocument();
      expect(within(list).getByText('aws_dynamodb_table.users')).toBeInTheDocument();
      expect(within(list).getByText('aws_sqs_queue.jobs')).toBeInTheDocument();
      // Grouped by category chip: two creations, one update, no deletes.
      expect(within(modal).getAllByText(/\+ create/)).toHaveLength(2);
      expect(within(modal).getByText('~ update')).toBeInTheDocument();
      expect(within(modal).queryByText('− delete')).toBeNull();

      fireEvent.click(screen.getByTestId('sim-apply-confirm'));
      expect(onConfirmed).toHaveBeenCalledTimes(1);
      expect(onCancel).not.toHaveBeenCalled();

      // Escape backs out without touching the server.
      fireEvent.keyDown(window, { key: 'Escape' });
      expect(onCancel).toHaveBeenCalledTimes(1);
    });

    it('refuses honestly when no plan document is loaded', () => {
      render(
        <SimApplyConfirmModal
          open
          sessionId={SID}
          planDoc={null}
          onConfirmed={vi.fn()}
          onCancel={vi.fn()}
        />
      );

      expect(screen.getByTestId('sim-confirm-modal')).toBeInTheDocument();
      expect(screen.queryByTestId('sim-confirm-actions')).toBeNull();
      expect(
        screen.getByText(/No plan document loaded .* the server apply gate will refuse/)
      ).toBeInTheDocument();
    });
  });

  it('lists the Floci checklist with FOUND / MISSING / derived rows', async () => {
    svc.getSimStatus.mockResolvedValue({
      session_id: SID,
      status: 'retained',
      state: retainedState(TWO_HOURS_MS, CHECKLIST),
    });

    render(<SimulatedApplySection sessionId={SID} applyResult={APPLIED_RESULT} applyStageStatus="success" />);
    await flush();

    const checklist = screen.getByTestId('sim-checklist');
    expect(screen.getByTestId('sim-checklist-verdict').textContent).toContain('1 missing');
    expect(within(checklist).getByTestId('sim-check-item-aws_s3_bucket.assets').textContent).toContain('FOUND');
    expect(within(checklist).getByTestId('sim-check-item-aws_dynamodb_table.users').textContent).toContain('MISSING');
    const derived = within(checklist).getByTestId('sim-check-item-random_pet.prefix');
    expect(derived.textContent).toContain('derived configuration resource');
    expect(derived.textContent).not.toContain('MISSING');
    expect(screen.getByTestId('sim-reverify-btn')).toBeInTheDocument();
  });

  it('re-verifies against Floci on demand', async () => {
    svc.getSimStatus.mockResolvedValue({
      session_id: SID,
      status: 'retained',
      state: retainedState(TWO_HOURS_MS, CHECKLIST),
    });

    render(<SimulatedApplySection sessionId={SID} />);
    await flush();

    fireEvent.click(screen.getByTestId('sim-reverify-btn'));
    await flush();
    expect(svc.verifySimResources).toHaveBeenCalledWith(SID);
    expect(screen.getByTestId('sim-log-console').textContent).toContain('re-verified against Floci');
  });

  it('flips to the torn-down, namespace-empty state after a confirmed destroy', async () => {
    svc.getSimStatus.mockResolvedValue({
      session_id: SID,
      status: 'retained',
      state: retainedState(TWO_HOURS_MS, CHECKLIST),
    });

    render(<SimulatedApplySection sessionId={SID} />);
    await flush();

    // Teardown is a two-step: arm the destructive button, then confirm the bar.
    fireEvent.click(screen.getByTestId('sim-destroy-btn'));
    expect(screen.getByTestId('sim-destroy-bar')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('sim-destroy-confirm'));
    await flush();

    expect(svc.destroySimResources).toHaveBeenCalledWith(SID);
    expect(screen.getByTestId('sim-torn-down-note').textContent).toContain('namespace empty');
    expect(screen.queryByTestId('sim-countdown')).toBeNull();
    expect(screen.queryByTestId('sim-destroy-btn')).toBeNull();
    expect(screen.getAllByText('GONE')).toHaveLength(3);
    expect(toastMock.success).toHaveBeenCalled();
  });

  it('counts down to the auto-destroy deadline', async () => {
    vi.useFakeTimers();
    svc.getSimStatus.mockResolvedValue({
      session_id: SID,
      status: 'retained',
      state: retainedState(TWO_HOURS_MS, CHECKLIST),
    });

    render(<SimulatedApplySection sessionId={SID} />);
    await flush();

    expect(screen.getByTestId('sim-countdown').textContent).toContain('auto-destroy in 02:00:00');

    // One tick later the deadline is one second closer — still north of an hour.
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    expect(screen.getByTestId('sim-countdown').textContent).toMatch(/auto-destroy in 01:59:/);
  });

  it('shows results only in readOnly — every writer disappears', async () => {
    svc.getSimStatus.mockResolvedValue({
      session_id: SID,
      status: 'retained',
      state: retainedState(TWO_HOURS_MS, CHECKLIST),
    });

    render(<SimulatedApplySection readOnly sessionId={SID} />);
    await flush();

    // Read-outs stay…
    expect(screen.getByTestId('sim-watermark-banner')).toBeInTheDocument();
    expect(screen.getByTestId('sim-policy-line').textContent).toContain('target=floci');
    expect(screen.getByTestId('sim-checklist')).toBeInTheDocument();
    // …while every mutation vanishes from the document.
    expect(screen.queryByTestId('sim-profile-select')).toBeNull();
    expect(screen.queryByTestId('sim-enable-btn')).toBeNull();
    expect(screen.queryByTestId('sim-disable-btn')).toBeNull();
    expect(screen.queryByTestId('sim-materialize-btn')).toBeNull();
    expect(screen.queryByTestId('sim-reverify-btn')).toBeNull();
    expect(screen.queryByTestId('sim-destroy-btn')).toBeNull();
    expect(screen.queryByTestId('sim-countdown')).toBeNull();
    expect(svc.setSimPolicy).not.toHaveBeenCalled();
    expect(svc.destroySimResources).not.toHaveBeenCalled();
  });

  it('degrades gracefully when the policy read fails', async () => {
    svc.getSimPolicy.mockRejectedValue(new Error('sim service unreachable'));

    render(<SimulatedApplySection sessionId={SID} />);
    await flush();

    // Still mounted, still labelled — just honest about what it could not read.
    expect(screen.getByTestId('sim-section')).toBeInTheDocument();
    expand();
    expect(screen.getByTestId('sim-policy-line').textContent).toMatch(/Server policy unavailable/);
    expect(screen.getByTestId('sim-policy-line').textContent).toContain('sim service unreachable');
  });
});
