// SPDX-License-Identifier: MPL-2.0
/**
 * Behavioural tests for the Architect stage (F3.5).
 *
 * The service module is mocked wholesale — no socket, no backend, no flake. What is
 * exercised is the contract a reviewer feels: the consulting state, the priced grid
 * (including the card that honestly admits it has no price), the selection round trip
 * and the recovery path when the API says no.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';

const harness = vi.hoisted(() => ({
  listRecipes: vi.fn(),
  createArchitectSession: vi.fn(),
  selectOption: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock('../services/architectService', () => ({
  listRecipes: harness.listRecipes,
  createArchitectSession: harness.createArchitectSession,
  selectOption: harness.selectOption,
  ArchitectApiError: class ArchitectApiError extends Error {
    status: number;
    constructor(message: string, status: number) {
      super(message);
      this.name = 'ArchitectApiError';
      this.status = status;
    }
  },
}));

vi.mock('react-hot-toast', () => ({
  default: { success: harness.toastSuccess, error: harness.toastError },
}));

import ArchitectStage from '../pipeline/ArchitectStage';
import type { ArchitectSelectionPayload } from '../pipeline/ArchitectStage';

const CHEAPEST = {
  id: 'opt-cheap',
  session_id: 'ses-1',
  rank: 1,
  recipe_slug: 'serverless-api',
  variant_key: 'lambda-cloudfront',
  title: 'Budget Lambda API',
  badges: ['cheapest'],
  est_monthly_usd: 12.34,
  est_annual_usd: 148.08,
  cost_breakdown: {
    spec: { service: 'AWSLambda' },
    quote: { monthly_usd: '12.34', price_status: 'known' },
    rows: [
      { address: 'lambda.thumbnails', monthly_usd: '9.00' },
      { address: 'cloudfront.edges', monthly_usd: '3.34' },
    ],
  },
  levers: [
    { id: 'spot', title: 'Spot for batch workers', estimated_savings_usd_monthly: 4.2, basis: 'reference rates' },
  ],
  confidence: 'medium',
  params: { region: 'us-east-1' },
  validation: { valid: true, checks: ['structural checks ok'], problems: [] },
  note: '',
  files_count: 3,
};

const RESILIENT = {
  id: 'opt-resilient',
  session_id: 'ses-1',
  rank: 2,
  recipe_slug: 'container-service',
  variant_key: 'ecs-fargate-multi-az',
  title: 'Multi-AZ ECS Service',
  badges: ['most-resilient'],
  est_monthly_usd: 88.0,
  est_annual_usd: 1056.0,
  cost_breakdown: null,
  levers: [],
  confidence: 'high',
  params: { desired_count: 3 },
  validation: { valid: true, checks: ['structural checks ok'], problems: [] },
  note: '',
  prices_as_of: '2026-02-01',
};

const UNPRICED = {
  id: 'opt-unpriced',
  session_id: 'ses-1',
  rank: 3,
  recipe_slug: 'gpu-training',
  variant_key: 'sagemaker-training',
  title: 'GPU Training Stack',
  badges: [],
  est_monthly_usd: null,
  est_annual_usd: null,
  cost_breakdown: null,
  levers: [],
  confidence: 'low',
  params: {},
  validation: { valid: false, checks: ['tofu validation skipped - binary unavailable'], problems: [] },
  note: 'no catalogue price for this instance family',
};

const PROPOSAL = {
  session_id: 'ses-1',
  status: 'proposed',
  intent: 'api',
  options: [CHEAPEST, RESILIENT, UNPRICED],
  count: 3,
  persisted: false,
  prices_as_of: '2026-01-15',
};

const cardWithTitle = (title: string): HTMLElement => {
  const cards = screen.getAllByTestId('architect-option-card');
  const match = cards.find((card) => within(card).queryByText(title));
  if (!match) throw new Error(`no card titled ${title}`);
  return match;
};

describe('ArchitectStage', () => {
  beforeEach(() => {
    harness.listRecipes.mockReset().mockResolvedValue([{ slug: 'serverless-api' }]);
    harness.createArchitectSession.mockReset();
    harness.selectOption.mockReset();
    harness.toastSuccess.mockReset();
    harness.toastError.mockReset();
  });

  it('starts idle and disables the proposal button until a prompt exists', () => {
    render(<ArchitectStage projectId="proj-1" />);
    expect(screen.getByTestId('architect-empty')).toBeInTheDocument();
    expect(screen.getByTestId('propose-button')).toBeDisabled();
  });

  it('flows consulting -> grid with three priced cards, honest chips and stamps', async () => {
    let release: ((value: unknown) => void) | undefined;
    harness.createArchitectSession.mockReturnValue(
      new Promise((resolve) => {
        release = resolve;
      })
    );

    const onSelected = vi.fn();
    render(<ArchitectStage projectId="proj-1" onSelected={onSelected} />);

    fireEvent.change(screen.getByTestId('architect-prompt'), {
      target: { value: 'thumbnail service' },
    });
    fireEvent.click(screen.getByTestId('propose-button'));

    // Loading is announced, not silently blank.
    expect(screen.getByTestId('architect-loading')).toHaveTextContent('Consulting the Architect');
    expect(harness.createArchitectSession).toHaveBeenCalledWith('proj-1', 'thumbnail service');

    release?.(PROPOSAL);

    await waitFor(() => expect(screen.getAllByTestId('architect-option-card')).toHaveLength(3));
    expect(screen.queryByTestId('architect-loading')).not.toBeInTheDocument();

    // Cheapest badge lands on the cheap card, coloured as such.
    const cheapCard = cardWithTitle('Budget Lambda API');
    expect(within(cheapCard).getByTestId('option-badge')).toHaveAttribute('data-tone', 'cheapest');
    expect(within(cheapCard).getByTestId('option-monthly')).toHaveTextContent('$12.34');
    expect(within(cheapCard).getByTestId('option-annual')).toHaveTextContent('$148.08');
    expect(within(cheapCard).getByTestId('option-confidence')).toHaveTextContent('confidence: medium');

    // The unpriced option says so instead of printing $0.
    const unpricedCard = cardWithTitle('GPU Training Stack');
    expect(within(unpricedCard).getByTestId('option-unpriced')).toHaveTextContent('unpriced — fail-closed');
    expect(within(unpricedCard).queryByText('$0.00')).toBeNull();
    expect(within(unpricedCard).getByTestId('option-validation')).toHaveTextContent('tofu validation skipped');

    // Every card carries a provenance stamp (option-level wins over proposal-level).
    expect(screen.getAllByTestId('prices-as-of')).toHaveLength(3);
    expect(within(cardWithTitle('Multi-AZ ECS Service')).getByTestId('prices-as-of')).toHaveTextContent('2026-02-01');
    expect(within(cheapCard).getByTestId('prices-as-of')).toHaveTextContent('2026-01-15');

    // Persisted:false is surfaced rather than glossed over.
    expect(screen.getByTestId('persisted-warning')).toBeInTheDocument();

    // Cost-driver mini bars come from the breakdown rows.
    expect(within(cheapCard).getAllByTestId('cost-driver')).toHaveLength(2);
  });

  it('posts the selection and reports it upward', async () => {
    harness.createArchitectSession.mockResolvedValue(PROPOSAL);
    harness.selectOption.mockResolvedValue({
      session_id: 'ses-1',
      option_id: 'opt-cheap',
      status: 'selected',
      persisted: true,
    });

    const onSelected = vi.fn<(payload: ArchitectSelectionPayload) => void>();
    render(<ArchitectStage projectId="proj-1" onSelected={onSelected} />);

    fireEvent.change(screen.getByTestId('architect-prompt'), { target: { value: 'go' } });
    fireEvent.click(screen.getByTestId('propose-button'));
    await waitFor(() => expect(screen.getAllByTestId('architect-option-card')).toHaveLength(3));

    fireEvent.click(within(cardWithTitle('Budget Lambda API')).getByTestId('select-design-button'));

    await waitFor(() => expect(harness.selectOption).toHaveBeenCalledWith('ses-1', 'opt-cheap'));
    await waitFor(() => expect(onSelected).toHaveBeenCalledTimes(1));
    const payload = onSelected.mock.calls[0][0];
    expect(payload.session_id).toBe('ses-1');
    expect(payload.option_id).toBe('opt-cheap');
    expect(payload.option.title).toBe('Budget Lambda API');
    expect(payload.persisted).toBe(true);
    expect(harness.toastSuccess).toHaveBeenCalled();

    await waitFor(() => expect(screen.getByTestId('selected-chip')).toBeInTheDocument());
    // The chosen card stops offering to choose itself again.
    expect(
      within(cardWithTitle('Budget Lambda API')).getByTestId('select-design-button')
    ).toBeDisabled();
  });

  it('degrades to an honest error state and recovers on retry', async () => {
    harness.createArchitectSession
      .mockRejectedValueOnce(new Error('HTTP 500: the recipe catalog could not be read'))
      .mockResolvedValueOnce(PROPOSAL);

    render(<ArchitectStage projectId="proj-1" />);
    fireEvent.change(screen.getByTestId('architect-prompt'), { target: { value: 'batch etl' } });
    fireEvent.click(screen.getByTestId('propose-button'));

    await waitFor(() => expect(screen.getByTestId('architect-error')).toBeInTheDocument());
    expect(screen.getByTestId('architect-error-message')).toHaveTextContent('recipe catalog could not be read');
    expect(screen.queryByTestId('architect-grid')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('retry-button'));
    await waitFor(() => expect(screen.getAllByTestId('architect-option-card')).toHaveLength(3));
    expect(screen.queryByTestId('architect-error')).not.toBeInTheDocument();
    expect(harness.createArchitectSession).toHaveBeenCalledTimes(2);
  });

  it('compares designs in a table when asked', async () => {
    harness.createArchitectSession.mockResolvedValue(PROPOSAL);
    render(<ArchitectStage projectId="proj-1" />);
    fireEvent.change(screen.getByTestId('architect-prompt'), { target: { value: 'go' } });
    fireEvent.click(screen.getByTestId('propose-button'));
    await waitFor(() => expect(screen.getAllByTestId('architect-option-card')).toHaveLength(3));

    fireEvent.click(screen.getByTestId('toggle-compare'));
    await waitFor(() => expect(screen.getByTestId('architect-compare-table')).toBeInTheDocument());
    expect(screen.getAllByTestId('compare-row')).toHaveLength(3);
  });
});
