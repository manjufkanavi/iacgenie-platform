// SPDX-License-Identifier: MPL-2.0
/**
 * BUG 4 — focused suite for ServicesPlanCards itself (the unified services-first
 * view). The panel-level pins live in InlineReviewPanel.compositeSpec.test.tsx;
 * this suite pins the component contract directly: friendly-name mapping +
 * unknown fallback, lane grouping (incl. pure-CM), summary chips, 12/lane cap
 * with "+N more", CM target chips sorted by key, and the raw-JSON disclosure.
 */
import { describe, expect, it } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import ServicesPlanCards, { describeServiceType } from '../pipeline/ServicesPlanCards';
import { parseSpecPayload } from '../pipeline/compositeSpec';

const renderCards = (spec: unknown) => {
  const { parsed, rawText } = parseSpecPayload(spec);
  if (!parsed) throw new Error('test fixture failed to parse');
  return render(<ServicesPlanCards spec={parsed} rawText={rawText} />);
};

describe('ServicesPlanCards — describeServiceType', () => {
  it('maps known types to friendly names (prefix match)', () => {
    expect(describeServiceType('aws_instance').name).toBe('Compute VM');
    expect(describeServiceType('aws_db_instance').name).toBe('Database');
    expect(describeServiceType('google_storage_bucket').name).toBe('Object storage');
  });

  it('falls back to a generic card for unknown types', () => {
    const meta = describeServiceType('totally_made_up_resource');
    expect(meta.name).toBe('Cloud resource');
    expect(meta.description).toBeTruthy();
  });
});

describe('ServicesPlanCards — lanes and chips', () => {
  it('renders provider/region/resource-count summary chips for a flat spec', () => {
    renderCards({
      provider: 'aws',
      region: 'us-west-2',
      resources: [{ type: 'aws_instance', name: 'app' }],
    });
    expect(screen.getByText('aws')).toBeInTheDocument();
    expect(screen.getByText('us-west-2')).toBeInTheDocument();
    expect(screen.getByText('1')).toBeInTheDocument();
  });

  it('caps the provisioning lane at 12 cards and reports the remainder', () => {
    const resources = Array.from({ length: 15 }, (_, i) => ({ type: 'aws_instance', name: `web-${i}` }));
    renderCards({ provider: 'aws', resources });
    const lane = screen.getByTestId('services-lane-provisioning');
    expect(within(lane).getAllByRole('listitem')).toHaveLength(12);
    expect(within(lane).getByText(/\+3 more resources/)).toBeInTheDocument();
  });

  it('renders CM components as tool badge + intent + sorted target chips', () => {
    renderCards({
      provider: 'aws',
      resources: [{ type: 'aws_instance', name: 'web' }],
      components: [
        { id: 'infra', tool: 'opentofu', resources: [{ type: 'aws_instance', name: 'web' }] },
        { id: 'cfg', tool: 'chef', intent: 'lock down ssh', targets: { zeta: 'last', alpha: 'first' } },
      ],
    });
    const config = screen.getByTestId('services-lane-configuration');
    expect(within(config).getByText('chef')).toBeInTheDocument();
    expect(within(config).getByText('lock down ssh')).toBeInTheDocument();
    // Sorted-by-key rendering: alpha chip appears before zeta chip.
    const alpha = within(config).getByTestId('cm-target-chip-alpha');
    const zeta = within(config).getByTestId('cm-target-chip-zeta');
    expect(alpha.textContent).toBe('alpha=first');
    expect(zeta.textContent).toBe('zeta=last');
    expect(alpha.compareDocumentPosition(zeta)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  });

  it('hides the provisioning lane for pure-CM existing-infrastructure specs', () => {
    renderCards({
      provider: 'existing-infrastructure',
      components: [{ id: 'cfg', tool: 'puppet', intent: 'tune kernel', targets: {} }],
    });
    expect(screen.queryByTestId('services-lane-provisioning')).not.toBeInTheDocument();
    const config = screen.getByTestId('services-lane-configuration');
    expect(within(config).getByText(/Nothing new is provisioned/)).toBeInTheDocument();
  });

  it('keeps raw JSON behind a Technical details disclosure', () => {
    renderCards({ provider: 'aws', resources: [] });
    expect(screen.getByText('Technical details (raw JSON)')).toBeInTheDocument();
    expect(screen.queryByText('View raw JSON')).not.toBeInTheDocument();
  });

  it('shows an empty-state note when nothing usable is present', () => {
    renderCards({ provider: 'aws' });
    expect(screen.getByText('(no resources declared)')).toBeInTheDocument();
  });
});
