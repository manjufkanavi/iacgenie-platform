// SPDX-License-Identifier: MPL-2.0
/**
 * Card P2.2 \u2014 PipelineRail dual-track lanes (opt-in `tracks` prop).
 *   * Without `tracks` \u2192 byte-identical single-lane render (mirrors the F1.5
 *     cmGroups contract; that suite stays green untouched).
 *   * With `tracks` AND configure/verify phases \u2192 both lane labels render and
 *     each group lands in its own lane.
 *   * With `tracks` but NO CM phases \u2192 single lane (legacy shape wins over the
 *     label request \u2014 never draw an empty Configuration track).
 */
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import PipelineRail from '../pipeline/PipelineRail';
import type { RailPhaseState } from '../pipeline/PipelineRail';
import type { PipelinePhase } from '../types';

const CORE_PHASES: PipelinePhase[] = [
  'clarify', 'generate', 'format', 'static_analysis', 'init', 'validate',
  'plan_review', 'plan', 'apply_review', 'apply', 'escalate', 'complete',
];

const GROUP_LABELS = ['Preparation', 'Generation', 'Validation', 'Review', 'Deployment'];

const TRACKS = {
  provisioningLabel: 'Provisioning \u00b7 OpenTofu',
  configurationLabel: 'Configuration \u00b7 ansible',
};

const renderRail = (
  phases: PipelinePhase[],
  phaseStates: Record<string, RailPhaseState> = {},
  tracks?: typeof TRACKS
) => render(<PipelineRail phases={phases} currentPhase={null} phaseStates={phaseStates} {...(tracks ? { tracks } : {})} />);

/** Which lane section (by aria-label) contains a given group label. */
const laneOf = (label: string): string | null => {
  const node = screen.queryByText(label);
  if (!node) return null;
  return node.closest('section')?.getAttribute('aria-label') ?? null;
};

describe('PipelineRail dual-track lanes (P2.2)', () => {
  it('renders the single legacy lane when `tracks` is absent', () => {
    renderRail([...CORE_PHASES, 'configure', 'verify']);

    // Same shape as the pre-P2.2 rail: one ol, no lane headers.
    expect(screen.getByLabelText('Pipeline stages')).toBeInTheDocument();
    expect(screen.queryByTestId('rail-track-provisioning')).not.toBeInTheDocument();
    expect(screen.queryByTestId('rail-track-configuration')).not.toBeInTheDocument();
    for (const label of [...GROUP_LABELS, 'Configuration', 'Verification']) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
  });

  it('splits into two labelled lanes when tracks + CM phases are present', () => {
    renderRail([...CORE_PHASES, 'configure', 'verify'], { configure: 'completed', verify: 'active' }, TRACKS);

    // Both lane headers render.
    expect(screen.getByTestId('rail-track-provisioning').textContent).toBe('Provisioning \u00b7 OpenTofu');
    expect(screen.getByTestId('rail-track-configuration').textContent).toBe('Configuration \u00b7 ansible');

    // Groups land in the correct lanes.
    for (const label of GROUP_LABELS) {
      expect(laneOf(label)).toBe(TRACKS.provisioningLabel);
    }
    expect(laneOf('Configuration')).toBe(TRACKS.configurationLabel);
    expect(laneOf('Verification')).toBe(TRACKS.configurationLabel);
  });

  it('stays single-lane when tracks are supplied but no CM phases exist', () => {
    renderRail(CORE_PHASES, {}, TRACKS);

    expect(screen.getByLabelText('Pipeline stages')).toBeInTheDocument();
    expect(screen.queryByTestId('rail-track-provisioning')).not.toBeInTheDocument();
    expect(screen.queryByText('Configuration')).not.toBeInTheDocument();
    expect(screen.queryByText('Verification')).not.toBeInTheDocument();
  });

  it('omits the Configuration lane when only `configure` was reached', () => {
    renderRail([...CORE_PHASES, 'configure'], { configure: 'active' }, TRACKS);

    expect(screen.getByTestId('rail-track-provisioning')).toBeInTheDocument();
    expect(screen.getByTestId('rail-track-configuration')).toBeInTheDocument();
    expect(laneOf('Configuration')).toBe(TRACKS.configurationLabel);
    expect(screen.queryByText('Verification')).not.toBeInTheDocument();
  });
});
