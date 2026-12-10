// SPDX-License-Identifier: MPL-2.0
/**
 * Assumptions-drawer tests (F3.5). The drawer is where a reviewer steers every dollar
 * the estimator prints, so the tests pin the three behaviours that protect them:
 * numbers are SENT AS NUMBERS, a non-persisted write is flagged loudly, and cancelling
 * never mutates anything.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const harness = vi.hoisted(() => ({
  getAssumptions: vi.fn(),
  putAssumptions: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock('../services/costService', () => ({
  getAssumptions: harness.getAssumptions,
  putAssumptions: harness.putAssumptions,
}));

vi.mock('react-hot-toast', () => ({
  default: { success: harness.toastSuccess, error: harness.toastError },
}));

import AssumptionsDrawer from '../pipeline/AssumptionsDrawer';

const VALUES = {
  lambda_gb_seconds_per_month: 512000000,
  lambda_requests_per_month: 3000000,
  s3_gb_months: 100,
  data_transfer_gb_per_month: 50,
  nat_gateway_hourly: true,
};

describe('AssumptionsDrawer', () => {
  beforeEach(() => {
    harness.getAssumptions.mockReset();
    harness.putAssumptions.mockReset();
    harness.toastSuccess.mockReset();
    harness.toastError.mockReset();
  });

  it('stays out of the way while closed', () => {
    render(<AssumptionsDrawer open={false} projectId="proj-1" onClose={vi.fn()} />);
    expect(screen.queryByTestId('assumptions-drawer')).not.toBeInTheDocument();
    expect(harness.getAssumptions).not.toHaveBeenCalled();
  });

  it('loads the effective assumptions and focuses the first field', async () => {
    harness.getAssumptions.mockResolvedValue({
      project_id: 'proj-1',
      assumptions: Object.entries(VALUES).map(([key, value]) => ({ key, value })),
      values: VALUES,
      persisted: true,
      note: null,
    });

    render(<AssumptionsDrawer open projectId="proj-1" onClose={vi.fn()} />);

    await waitFor(() => expect(harness.getAssumptions).toHaveBeenCalledWith('proj-1'));
    await waitFor(() =>
      expect(screen.getByTestId('assumption-input-s3_gb_months')).toHaveValue('100')
    );
    expect(await screen.findByLabelText('Lambda GB-seconds / month')).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId('assumption-input-lambda_gb_seconds_per_month')).toHaveFocus()
    );
    // A persisted read needs no warning.
    expect(screen.queryByTestId('assumptions-not-persisted')).not.toBeInTheDocument();
  });

  it('saves edited values as parsed primitives', async () => {
    harness.getAssumptions.mockResolvedValue({
      project_id: 'proj-1',
      assumptions: [],
      values: { s3_gb_months: 100, nat_gateway_hourly: true },
      persisted: true,
      note: null,
    });
    harness.putAssumptions.mockResolvedValue({
      project_id: 'proj-1',
      assumptions: [],
      values: { s3_gb_months: 250, nat_gateway_hourly: true },
      persisted: true,
      written: 2,
      note: null,
    });
    const onSaved = vi.fn();
    const user = userEvent.setup();

    render(<AssumptionsDrawer open projectId="proj-1" onClose={vi.fn()} onSaved={onSaved} />);
    const input = await screen.findByTestId('assumption-input-s3_gb_months');
    await user.clear(input);
    await user.type(input, '250');
    await user.click(screen.getByTestId('save-assumptions'));

    await waitFor(() => expect(harness.putAssumptions).toHaveBeenCalledTimes(1));
    const [projectId, payload] = harness.putAssumptions.mock.calls[0];
    expect(projectId).toBe('proj-1');
    expect(payload).toEqual({ s3_gb_months: 250, nat_gateway_hourly: true });
    expect(typeof payload.s3_gb_months).toBe('number');
    expect(harness.toastSuccess).toHaveBeenCalled();
    expect(onSaved).toHaveBeenCalledWith({ s3_gb_months: 250, nat_gateway_hourly: true });
  });

  it('warns when the backend says the write was not persisted', async () => {
    harness.getAssumptions.mockResolvedValue({
      project_id: 'proj-1',
      assumptions: [],
      values: { s3_gb_months: 100 },
      persisted: false,
      note: 'no database adapter configured',
    });
    harness.putAssumptions.mockResolvedValue({
      project_id: 'proj-1',
      assumptions: [],
      values: { s3_gb_months: 100 },
      persisted: false,
      written: 0,
      note: 'validated but NOT saved',
    });
    const user = userEvent.setup();

    render(<AssumptionsDrawer open projectId="proj-1" onClose={vi.fn()} />);
    await screen.findByTestId('assumptions-not-persisted');

    await user.click(screen.getByTestId('save-assumptions'));
    await waitFor(() => expect(harness.putAssumptions).toHaveBeenCalled());
    await waitFor(() => expect(harness.toastError).toHaveBeenCalled());

    const warning = screen.getByTestId('assumptions-not-persisted');
    expect(warning).toHaveTextContent('Not persisted');
    expect(warning).toHaveTextContent('NOT saved');
  });

  it('cancels without writing anything', async () => {
    harness.getAssumptions.mockResolvedValue({
      project_id: 'proj-1',
      assumptions: [],
      values: { s3_gb_months: 100 },
      persisted: true,
      note: null,
    });
    const onClose = vi.fn();
    const user = userEvent.setup();

    render(<AssumptionsDrawer open projectId="proj-1" onClose={onClose} />);
    await screen.findByTestId('assumption-input-s3_gb_months');

    await user.click(screen.getByTestId('cancel-assumptions'));

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(harness.putAssumptions).not.toHaveBeenCalled();
  });

  it('closes on Escape and reports a failed load honestly', async () => {
    harness.getAssumptions.mockRejectedValue(new Error('HTTP 500: assumptions unreadable'));
    const onClose = vi.fn();
    const user = userEvent.setup();

    render(<AssumptionsDrawer open projectId="proj-1" onClose={onClose} />);
    const error = await screen.findByTestId('assumptions-error');
    expect(error).toHaveTextContent('assumptions unreadable');
    // The save button is inert while the read failed - no blind writes.
    expect(screen.getByTestId('save-assumptions')).toBeDisabled();

    await user.keyboard('{Escape}');
    expect(onClose).toHaveBeenCalled();

    // Sanity: the drawer really is a modal landmark.
    expect(screen.getByRole('dialog', { name: 'Usage assumptions' })).toBeInTheDocument();
    expect(within(screen.getByTestId('assumptions-drawer')).getByTestId('assumptions-error')).toBeDefined();
  });
});
