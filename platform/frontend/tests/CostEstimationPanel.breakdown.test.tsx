// SPDX-License-Identifier: MPL-2.0
/**
 * Plan-level breakdown tests for CostEstimationPanel (F3.5).
 *
 * Two promises are under test: the ADDITIVE one (a supplied plan yields per-resource
 * rows, a total, and a coverage sentence that refuses to call an unknown price zero)
 * and the BACKWARD-COMPATIBLE one (no plan -> the legacy simulation panel renders
 * exactly as before and no pricing request is made at all).
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const harness = vi.hoisted(() => ({ estimate: vi.fn() }));

vi.mock('../services/costService', () => ({
  estimate: harness.estimate,
}));

import CostEstimationPanel from '../pipeline/CostEstimationPanel';

const PLAN_JSON = {
  format_version: '1.2',
  resource_changes: [
    { address: 'aws_s3_bucket.assets' },
    { address: 'aws_lambda_function.thumbs' },
  ],
};

const ESTIMATE = {
  breakdown: [
    {
      address: 'aws_s3_bucket.assets',
      resource_type: 'aws_s3_bucket',
      quote: { monthly_usd: '1.2500', price_status: 'known', confidence: 'medium' },
    },
    {
      address: 'aws_lambda_function.thumbs',
      resource_type: 'aws_lambda_function',
      quote: { monthly_usd: '3.4000', price_status: 'known', confidence: 'high' },
    },
    {
      address: 'aws_ecs_service.api',
      resource_type: 'aws_ecs_service',
      quote: { monthly_usd: '12.1000', price_status: 'known', confidence: 'low' },
    },
    {
      address: 'aws_bedrock_runtime.model',
      resource_type: 'aws_bedrock_runtime',
      quote: { monthly_usd: null, price_status: 'unknown_price', confidence: 'low', note: 'no pricing mapping yet' },
    },
    {
      address: 'aws_neptune_cluster.graph',
      resource_type: 'aws_neptune_cluster',
      quote: { monthly_usd: null, price_status: 'unknown_price', confidence: 'low' },
    },
  ],
  total_monthly_usd: '16.7500',
  coverage: { priced: 3, unknown: 2 },
  prices_as_of: '2026-01-15',
  source: 'seed',
};

describe('CostEstimationPanel — plan-level breakdown', () => {
  beforeEach(() => {
    harness.estimate.mockReset();
  });

  it('prices a supplied plan and renders rows, total and coverage', async () => {
    harness.estimate.mockResolvedValue(ESTIMATE);

    render(<CostEstimationPanel planJson={PLAN_JSON} projectId="proj-1" />);

    await waitFor(() => expect(harness.estimate).toHaveBeenCalledTimes(1));
    expect(harness.estimate).toHaveBeenCalledWith({ planJson: PLAN_JSON, projectId: 'proj-1' });

    await waitFor(() => expect(screen.getAllByTestId('plan-breakdown-row')).toHaveLength(5));

    // Per-resource rows carry address, type, money and confidence.
    const firstRow = screen.getAllByTestId('plan-breakdown-row')[0];
    expect(within(firstRow).getByText('aws_s3_bucket.assets')).toBeInTheDocument();
    expect(within(firstRow).getByText('aws_s3_bucket')).toBeInTheDocument();
    expect(within(firstRow).getByText('$1.25')).toBeInTheDocument();
    expect(within(firstRow).getByText('medium')).toBeInTheDocument();

    // TOTAL row sums only the priced lines.
    expect(screen.getByTestId('plan-breakdown-total')).toHaveTextContent('$16.75');

    // Coverage sentence: honest arithmetic, explicitly not $0.
    expect(screen.getByTestId('plan-breakdown-coverage')).toHaveTextContent(
      '3 of 5 resources priced — 2 unknown (fail-closed, not $0)'
    );

    // Provenance stamp.
    expect(screen.getByTestId('plan-prices-as-of')).toHaveTextContent('prices as of 2026-01-15');
  });

  it('marks an unpriceable resource "unknown" instead of $0', async () => {
    harness.estimate.mockResolvedValue(ESTIMATE);
    render(<CostEstimationPanel planJson={PLAN_JSON} />);

    await waitFor(() => expect(screen.getAllByTestId('plan-breakdown-row')).toHaveLength(5));
    const unknownCells = screen.getAllByTestId('plan-breakdown-unknown');
    expect(unknownCells).toHaveLength(2);
    unknownCells.forEach((cell) => expect(cell).toHaveTextContent('unknown'));

    const table = screen.getByTestId('plan-breakdown-table');
    expect(table.textContent).not.toContain('$0.00');
  });

  it('collapses and re-expands the section', async () => {
    harness.estimate.mockResolvedValue(ESTIMATE);
    const user = userEvent.setup();
    render(<CostEstimationPanel planJson={PLAN_JSON} />);

    await waitFor(() => expect(screen.getAllByTestId('plan-breakdown-row')).toHaveLength(5));
    const toggle = screen.getByTestId('toggle-plan-breakdown');
    expect(toggle).toHaveAttribute('aria-expanded', 'true');

    await user.click(toggle);
    expect(screen.queryByTestId('plan-breakdown-table')).not.toBeInTheDocument();
    expect(screen.getByTestId('toggle-plan-breakdown')).toHaveAttribute('aria-expanded', 'false');
  });

  it('degrades to a dismissible warning while the legacy content still renders', async () => {
    harness.estimate.mockRejectedValue(new Error('HTTP 500: pricing service unavailable'));
    const user = userEvent.setup();

    render(<CostEstimationPanel planJson={PLAN_JSON} resources={[]} />);

    const warning = await screen.findByTestId('plan-breakdown-warning');
    expect(warning).toHaveTextContent('pricing service unavailable');
    // Legacy panel is untouched by the failure.
    expect(screen.getByText('LocalStack Cost Estimate')).toBeInTheDocument();

    await user.click(screen.getByTestId('dismiss-plan-warning'));
    expect(screen.queryByTestId('plan-breakdown-warning')).not.toBeInTheDocument();
  });

  it('renders the legacy panel untouched when no plan is supplied', () => {
    render(<CostEstimationPanel resources={[{ type: 'aws_s3_bucket', costDelta: 0 } as never]} />);

    // Distinctive legacy furniture, unchanged.
    expect(screen.getByText('LocalStack Cost Estimate')).toBeInTheDocument();
    expect(screen.getByText(/Estimated Savings:/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Refresh cost estimation' })).toBeInTheDocument();

    // No plan-level chrome, and crucially no pricing request.
    expect(screen.queryByTestId('plan-breakdown')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-breakdown-warning')).not.toBeInTheDocument();
    expect(harness.estimate).not.toHaveBeenCalled();
  });
});
