// SPDX-License-Identifier: MPL-2.0
/**
 * BUG 4 — InlineReviewPanel spec display is the unified services-first view
 * for BOTH flat-legacy and composite specs (SpecSummary/CompositeSpecCards
 * removed). Pins: friendly names + descriptions, lane grouping, summary
 * chips, cap behavior, raw-JSON disclosure, junk fallback, single Approve.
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
  render(<InlineReviewPanel onApprove={onApprove} onAbort={vi.fn()} refinedSpec={refinedSpec} />);
  return { onApprove };
};

describe('InlineReviewPanel — services-first spec view (BUG 4)', () => {
  it('flat legacy spec renders friendly service cards (no key/value dump)', () => {
    renderPanel(LEGACY_SPEC);
    expect(screen.getByTestId('services-plan-cards')).toBeInTheDocument();
    const lane = screen.getByTestId('services-lane-provisioning');
    expect(within(lane).getByText('Compute VM')).toBeInTheDocument();
    expect(within(lane).getByText('Virtual server (EC2).')).toBeInTheDocument();
    expect(within(lane).getByText('Object storage')).toBeInTheDocument();
    expect(within(lane).getByText('aws_instance.web')).toBeInTheDocument();
    // Summary chips
    expect(screen.getByText('us-east-1')).toBeInTheDocument();
    // The old generic dump is gone.
    expect(screen.queryByText('View raw JSON')).not.toBeInTheDocument();
    expect(screen.getByText('Technical details (raw JSON)')).toBeInTheDocument();
  });

  it('composite spec renders BOTH lanes with intent + target chips', () => {
    renderPanel(COMPOSITE_SPEC);
    expect(screen.getByTestId('services-lane-provisioning')).toBeInTheDocument();
    const config = screen.getByTestId('services-lane-configuration');
    expect(within(config).getByText('install & enable nginx')).toBeInTheDocument();
    expect(within(config).getByText('from_component=infra')).toBeInTheDocument();
    expect(within(config).getByText('selector=aws_instance.web')).toBeInTheDocument();
    expect(within(config).getByText('ansible')).toBeInTheDocument();
  });

  it('unknown resource types fall back to the raw type string', () => {
    renderPanel(JSON.stringify({ provider: 'aws', resources: [{ type: 'aws_mystery_box', name: 'x' }] }));
    const lane = screen.getByTestId('services-lane-provisioning');
    expect(within(lane).getByText('aws_mystery_box.x')).toBeInTheDocument();
    expect(within(lane).getByText('Cloud resource')).toBeInTheDocument();
  });

  it('caps service cards at 12 with a +N more note', () => {
    const resources = Array.from({ length: 15 }, (_, i) => ({ type: 'aws_instance', name: `web-${i}` }));
    renderPanel(JSON.stringify({ provider: 'aws', resources }));
    const lane = screen.getByTestId('services-lane-provisioning');
    expect(within(lane).getAllByRole('listitem')).toHaveLength(12);
    expect(within(lane).getByText(/\+3 more resources/)).toBeInTheDocument();
  });

  it('pure-CM spec (existing-infrastructure) shows ONLY the configuration lane', () => {
    const spec = JSON.stringify({
      provider: 'existing-infrastructure',
      components: [{ id: 'webcfg', tool: 'ansible', intent: 'harden sshd', targets: { selector: 'existing-hosts' } }],
    });
    renderPanel(spec);
    expect(screen.queryByTestId('services-lane-provisioning')).not.toBeInTheDocument();
    const config = screen.getByTestId('services-lane-configuration');
    expect(within(config).getByText(/Nothing new is provisioned/)).toBeInTheDocument();
    expect(within(config).getByText('harden sshd')).toBeInTheDocument();
  });

  it('keeps exactly ONE Approve control and fires it once', () => {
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
    expect(screen.queryByTestId('services-plan-cards')).not.toBeInTheDocument();
    expect(screen.getByText('this is not json {')).toBeInTheDocument();
  });
});
