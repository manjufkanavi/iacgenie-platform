// SPDX-License-Identifier: MPL-2.0
/**
 * Card P2.2 \u2014 InlineReviewPanel composite branch.
 *
 *   * LEGACY zero-diff proof: a flat spec (no `components`) renders exactly the
 *     historical SpecSummary and NEVER the two labeled cards.
 *   * Composite fixture (\u22651 opentofu AND \u22651 CM component) renders the
 *     Provisioning + Configuration cards; approval stays a SINGLE button.
 *   * Junk/string specs keep the raw-JSON escape hatch.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import InlineReviewPanel from '../pipeline/InlineReviewPanel';

const LEGACY_SPEC = JSON.stringify({
  provider: 'aws',
  region: 'us-east-1',
  resources: [
    { type: 'aws_instance', name: 'web' },
    { type: 'aws_s3_bucket', name: 'assets' },
  ],
});

const COMPOSITE_SPEC = JSON.stringify({
  provider: 'aws',
  resources: [
    { type: 'aws_instance', name: 'web' },
    { type: 'aws_s3_bucket', name: 'assets' },
  ],
  components: [
    { id: 'infra', tool: 'opentofu', resources: [
      { type: 'aws_instance', name: 'web' },
      { type: 'aws_s3_bucket', name: 'assets' },
    ] },
    { id: 'webcfg', tool: 'ansible', intent: 'install & enable nginx', targets: {
      from_component: 'infra',
      selector: 'aws_instance.web',
    } },
  ],
});

const renderPanel = (refinedSpec: unknown, onApprove = vi.fn()) => {
  render(
    <InlineReviewPanel
      onApprove={onApprove}
      onAbort={vi.fn()}
      refinedSpec={refinedSpec}
    />
  );
  return { onApprove };
};

describe('InlineReviewPanel \u2014 composite spec branch (P2.2)', () => {
  it('renders the legacy SpecSummary untouched for a flat spec (zero-diff proof)', () => {
    renderPanel(LEGACY_SPEC);

    // Legacy facts still surface via SpecSummary (fact card AND key/value dump)...
    expect(screen.getAllByText('provider').length).toBeGreaterThan(0);
    expect(screen.getAllByText('aws').length).toBeGreaterThan(0);
    // The legacy key/value dump shows resource fields individually (NOT the
    // composite card's joined `type.name` rows).
    expect(screen.getAllByText('aws_instance').length).toBeGreaterThan(0);
    // ...and NEITHER composite card ever appears.
    expect(screen.queryByText('Provisioning')).not.toBeInTheDocument();
    expect(screen.queryByText('Configuration')).not.toBeInTheDocument();
    expect(screen.queryByTestId('composite-spec-cards')).not.toBeInTheDocument();
  });

  it('treats an opentofu-only components[] spec as legacy (presence of components is NOT composite)', () => {
    const spec = JSON.stringify({
      provider: 'aws',
      components: [{ id: 'infra', tool: 'opentofu', resources: [{ type: 'aws_instance', name: 'web' }] }],
    });
    renderPanel(spec);

    expect(screen.queryByTestId('composite-spec-cards')).not.toBeInTheDocument();
    expect(screen.queryByText('Provisioning')).not.toBeInTheDocument();
  });

  it('renders both labeled cards for a composite spec', () => {
    renderPanel(COMPOSITE_SPEC);

    const cards = screen.getByTestId('composite-spec-cards');
    expect(cards).toBeInTheDocument();

    // Card A: Provisioning lists type.name rows from the top-level projection.
    const provisioning = screen.getByTestId('composite-card-provisioning');
    expect(screen.getByText('Provisioning')).toBeInTheDocument();
    expect(within(provisioning).getByText('aws_instance.web')).toBeInTheDocument();
    expect(within(provisioning).getByText('aws_s3_bucket.assets')).toBeInTheDocument();
    expect(within(provisioning).getByText('opentofu')).toBeInTheDocument();

    // Card B: Configuration shows intent + sorted key=value target chips + tool badge.
    const configuration = screen.getByTestId('composite-card-configuration');
    expect(screen.getByText('Configuration')).toBeInTheDocument();
    expect(within(configuration).getByText('install & enable nginx')).toBeInTheDocument();
    expect(within(configuration).getByText('from_component=infra')).toBeInTheDocument();
    expect(within(configuration).getByText('selector=aws_instance.web')).toBeInTheDocument();
    expect(within(configuration).getByText('ansible')).toBeInTheDocument();
  });

  it('keeps exactly ONE Approve control on the composite path and fires it once', () => {
    const { onApprove } = renderPanel(COMPOSITE_SPEC);

    const approveButtons = screen
      .getAllByRole('button')
      .filter((button) => /approve & continue/i.test(button.textContent || ''));
    expect(approveButtons).toHaveLength(1);

    fireEvent.click(approveButtons[0]);
    expect(onApprove).toHaveBeenCalledTimes(1);
  });

  it('falls back to the raw-JSON escape hatch for junk string specs', () => {
    renderPanel('this is not json {');

    expect(screen.queryByTestId('composite-spec-cards')).not.toBeInTheDocument();
    expect(screen.getByText('this is not json {')).toBeInTheDocument();
  });
});