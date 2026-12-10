// SPDX-License-Identifier: MPL-2.0
/**
 * Comparison-grid tests (F3.5). The ordering rule is the point of this table:
 * priced designs ascend by monthly cost, and a design the catalogue cannot price
 * sinks to the bottom carrying an explanation instead of masquerading as free.
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import ArchitectCompareTable, {
  sortOptionsForComparison,
} from '../pipeline/ArchitectCompareTable';
import type { ArchitectOption } from '../services/architectService';

const option = (overrides: Partial<ArchitectOption> & { id: string }): ArchitectOption =>
  ({
    recipe_slug: 'recipe',
    variant_key: 'variant',
    title: overrides.id,
    badges: [],
    est_monthly_usd: null,
    est_annual_usd: null,
    cost_breakdown: null,
    levers: [],
    confidence: 'low',
    params: {},
    validation: { valid: true, checks: [], problems: [] },
    ...overrides,
  }) as ArchitectOption;

const OPTIONS: ArchitectOption[] = [
  option({
    id: 'mid',
    title: 'Mid-sized ECS',
    est_monthly_usd: 88,
    est_annual_usd: 1056,
    confidence: 'high',
    badges: ['most-resilient'],
    levers: [{ id: 'rightsizing', title: 'Right-size tasks', estimated_savings_usd_monthly: 12.5, basis: 'CPU headroom' }],
  }),
  option({
    id: 'cheap',
    title: 'Cheap Lambda',
    est_monthly_usd: 12.34,
    est_annual_usd: 148.08,
    confidence: 'medium',
    badges: ['cheapest'],
  }),
  option({
    id: 'blind',
    title: 'Unpriced GPU stack',
    est_monthly_usd: null,
    confidence: 'low',
    note: 'no catalogue price for this instance family',
  }),
];

describe('sortOptionsForComparison', () => {
  it('puts priced options first, ascending, and unpriced last', () => {
    const sorted = sortOptionsForComparison(OPTIONS);
    expect(sorted.map((item) => item.id)).toEqual(['cheap', 'mid', 'blind']);
    expect(sorted[2].unpriced).toBe(true);
  });
});

describe('ArchitectCompareTable', () => {
  it('renders one row per option with the documented columns', () => {
    render(<ArchitectCompareTable options={OPTIONS} />);

    ['Design', 'Monthly', 'Annual', 'Confidence', 'Badges', 'Top lever'].forEach((column) =>
      expect(screen.getByRole('columnheader', { name: column })).toBeInTheDocument()
    );
    expect(screen.getAllByTestId('compare-row')).toHaveLength(3);
  });

  it('highlights the cheapest priced row and marks it as such', () => {
    render(<ArchitectCompareTable options={OPTIONS} />);
    const rows = screen.getAllByTestId('compare-row');

    expect(rows[0]).toHaveAttribute('data-option-id', 'cheap');
    expect(rows[0]).toHaveAttribute('data-cheapest', 'true');
    expect(within(rows[0]).getByTestId('cheapest-marker')).toHaveTextContent('cheapest');
    expect(rows[1]).toHaveAttribute('data-cheapest', 'false');
    expect(within(rows[0]).getByText('$12.34')).toBeInTheDocument();
    expect(within(rows[0]).getByText('$148.08')).toBeInTheDocument();
  });

  it('sorts the unknown-cost option last and explains why', () => {
    render(<ArchitectCompareTable options={OPTIONS} />);
    const rows = screen.getAllByTestId('compare-row');
    const last = rows[rows.length - 1];

    expect(last).toHaveAttribute('data-option-id', 'blind');
    expect(last).toHaveAttribute('data-unpriced', 'true');
    expect(within(last).getByTestId('compare-unknown-cost')).toHaveTextContent('unknown');
    expect(within(last).getByText('no catalogue price for this instance family')).toBeInTheDocument();
    expect(within(last).queryByText('$0.00')).toBeNull();
    // The footer states the rule the reader just observed.
    expect(screen.getByTestId('architect-compare-table')).toHaveTextContent('never displayed as $0');
  });

  it('shows the top lever and reports a selection back to the caller', async () => {
    const onSelect = vi.fn();
    const user = userEvent.setup();
    render(<ArchitectCompareTable options={OPTIONS} onSelect={onSelect} />);

    const midRow = screen.getAllByTestId('compare-row')[1];
    expect(within(midRow).getByTestId('compare-top-lever')).toHaveTextContent('Right-size tasks ($12.50/mo)');

    await user.click(within(screen.getAllByTestId('compare-row')[0]).getByTestId('compare-select-button'));
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect.mock.calls[0][0].id).toBe('cheap');
  });

  it('says so when there is nothing to compare', () => {
    render(<ArchitectCompareTable options={[]} />);
    expect(screen.getByTestId('compare-empty')).toBeInTheDocument();
  });
});
