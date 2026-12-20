// SPDX-License-Identifier: MPL-2.0
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import TofuPlanOutput from '../pipeline/TofuPlanOutput';
import { computeEligibility } from '../hooks/useTofuStages';
import type { TofuUiStageId } from '../hooks/useTofuStages';
import type { PlanDocument } from '../services/tofuPlanService';

// ---------------------------------------------------------------------------
// Fixture mirroring the REAL GET /api/tofu/<sid>/plan payload captured from the
// seeded `vfy22-demo4` session (4 aws resources, all "add"), plus one synthetic
// change/destroy pair so the grouped renderer + attribute-diff paths are covered.
// ---------------------------------------------------------------------------

const REAL_PLAN: PlanDocument = {
  format_version: '1.2',
  terraform_version: '1.12.5',
  timestamp: '2026-12-08T15:42:25Z',
  planned_add: 4,
  planned_change: 0,
  planned_destroy: 0,
  resource_summary: { add: 4, change: 0, destroy: 0, no_op: 0, read: 0, total: 4 },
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
      attributes: {
        added: ['bucket', 'grant', 'versioning', 'tags'],
        removed: [],
        updated: [],
        unchanged: 0,
      },
    },
    {
      address: 'aws_dynamodb_table.users',
      type: 'aws_dynamodb_table',
      name: 'users',
      provider_name: 'registry.opentofu.org/hashicorp/aws',
      mode: 'managed',
      actions: ['create'],
      category: 'add',
      attributes: {
        added: ['name', 'hash_key', 'billing_mode'],
        removed: [],
        updated: [],
        unchanged: 0,
      },
    },
    {
      address: 'aws_sqs_queue.jobs',
      type: 'aws_sqs_queue',
      name: 'jobs',
      provider_name: 'registry.opentofu.org/hashicorp/aws',
      mode: 'managed',
      actions: ['update'],
      category: 'change',
      attributes: {
        added: [],
        removed: [],
        updated: [{ attribute: 'visibility_timeout', before: '30', after: '60' }],
        unchanged: 4,
      },
    },
    {
      address: 'aws_s3_bucket.old',
      type: 'aws_s3_bucket',
      name: 'old',
      provider_name: 'registry.opentofu.org/hashicorp/aws',
      mode: 'managed',
      actions: ['delete'],
      category: 'destroy',
      attributes: {
        added: [],
        removed: ['bucket', 'versioning'],
        updated: [],
        unchanged: 0,
      },
    },
  ],
};

describe('TofuPlanOutput — structured real-plan mode', () => {
  it('renders the resource table grouped by category with addresses', () => {
    render(<TofuPlanOutput output="" planData={REAL_PLAN} />);

    // Every resource address is surfaced.
    expect(screen.getByText('aws_s3_bucket.assets')).toBeInTheDocument();
    expect(screen.getByText('aws_dynamodb_table.users')).toBeInTheDocument();
    expect(screen.getByText('aws_sqs_queue.jobs')).toBeInTheDocument();
    expect(screen.getByText('aws_s3_bucket.old')).toBeInTheDocument();

    // Category group headers carry their labels.
    expect(screen.getAllByText('Add').length).toBeGreaterThan(0);
    expect(screen.getAllByText('Change').length).toBeGreaterThan(0);
    expect(screen.getAllByText('Destroy').length).toBeGreaterThan(0);
  });

  it('shows the awaiting-approval banner and fires onApprove', () => {
    const onApprove = vi.fn();
    render(
      <TofuPlanOutput
        output=""
        planData={REAL_PLAN}
        planMeta={{ planSha256: 'abcd1234abcd1234abcd1234abcd1234abcd1234', approved: false }}
        onApprove={onApprove}
      />
    );

    expect(screen.getByText('Awaiting approval — apply is locked')).toBeInTheDocument();
    const approveBtn = screen.getByRole('button', { name: /Approve plan/i });
    fireEvent.click(approveBtn);
    expect(onApprove).toHaveBeenCalledTimes(1);
  });

  it('shows the approved banner with a revoke action', () => {
    const onRevoke = vi.fn();
    render(
      <TofuPlanOutput
        output=""
        planData={REAL_PLAN}
        planMeta={{
          planSha256: 'abcd1234abcd1234abcd1234abcd1234abcd1234',
          approved: true,
          approvedBy: 'uid-vfy22',
        }}
        onRevoke={onRevoke}
      />
    );

    expect(screen.getByText('Plan approved — apply unlocked')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Revoke/i }));
    expect(onRevoke).toHaveBeenCalledTimes(1);
  });

  it('expands a resource row to reveal its attribute diff', () => {
    render(<TofuPlanOutput output="" planData={REAL_PLAN} />);

    // Click the row button (not the address code, which routes to onResourceClick).
    fireEvent.click(screen.getByRole('button', { name: /aws_sqs_queue\.jobs/ }));
    expect(screen.getByText(/visibility_timeout/)).toBeInTheDocument();
    expect(screen.getByText('30')).toBeInTheDocument();
    expect(screen.getByText('60')).toBeInTheDocument();
  });

  it('toggles to the raw JSON view', () => {
    render(<TofuPlanOutput output="" planData={REAL_PLAN} />);
    fireEvent.click(screen.getByRole('button', { name: /Raw JSON/i }));
    // The serialized plan exposes backend keys absent from the table view.
    expect(screen.getByText(/"planned_add"/)).toBeInTheDocument();
    expect(screen.getByText(/"resource_summary"/)).toBeInTheDocument();
  });

  it('falls back to the legacy text console when no planData is supplied', () => {
    render(<TofuPlanOutput output={'# plan\n+ aws_s3_bucket.new'} mode="plan" />);
    // Legacy console landmark is present; the structured banner is not.
    expect(screen.getByLabelText('OpenTofu Console Logs')).toBeInTheDocument();
    expect(screen.queryByText('Awaiting approval — apply is locked')).not.toBeInTheDocument();
  });
});

describe('computeEligibility — VFY-2.3 apply approval gate', () => {
  const planDone = { plan: 'success' as const };
  const noRunning = new Set<TofuUiStageId>();

  it('keeps the legacy approximation when planApproval is omitted', () => {
    const gates = computeEligibility(planDone, noRunning, true, true);
    expect(gates.apply.enabled).toBe(true);
  });

  it('locks Apply when the plan exists but is not approved', () => {
    const gates = computeEligibility(planDone, noRunning, true, true, {
      hasPlan: true,
      approved: false,
    });
    expect(gates.apply.enabled).toBe(false);
    expect(gates.apply.reason).toMatch(/Approve the plan/i);
  });

  it('unlocks Apply once the plan is approved', () => {
    const gates = computeEligibility(planDone, noRunning, true, true, {
      hasPlan: true,
      approved: true,
    });
    expect(gates.apply.enabled).toBe(true);
  });

  it('locks Apply with a "run plan" reason when no plan is recorded', () => {
    const gates = computeEligibility(planDone, noRunning, true, true, {
      hasPlan: false,
      approved: false,
    });
    expect(gates.apply.enabled).toBe(false);
    expect(gates.apply.reason).toMatch(/Run Plan/i);
  });

  it('still requires the upstream chain before Plan regardless of approval', () => {
    const gates = computeEligibility({}, noRunning, true, true, {
      hasPlan: true,
      approved: true,
    });
    // P2b: Security sits between Validate and Plan, so Plan's immediate
    // prerequisite is now Security (fail-closed chain: nothing succeeded yet).
    expect(gates.plan.enabled).toBe(false);
    expect(gates.plan.reason).toMatch(/Security/i);
    expect(gates.validate.enabled).toBe(false);
    expect(gates.apply.enabled).toBe(false);
  });
});