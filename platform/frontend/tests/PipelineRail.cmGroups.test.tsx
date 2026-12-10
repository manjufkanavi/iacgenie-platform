// SPDX-License-Identifier: MPL-2.0
/**
 * F1.5 — the pipeline rail grows two OPTIONAL groups (Configuration,
 * Verification) for CM-enabled projects.
 *
 * The contract under test is asymmetric on purpose:
 *   * a pipeline that carries `configure` / `verify` LIGHTS the new groups;
 *   * a pipeline that does not renders EXACTLY the five groups it always did -
 *     no empty "Configuration" bubble sitting at the end of every deploy.
 */
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import PipelineRail, { type PipelineRailProps } from '../pipeline/PipelineRail';
import type { PipelinePhase } from '../types';

const CORE_PHASES: PipelinePhase[] = [
  'clarify', 'generate', 'format', 'static_analysis', 'init', 'validate',
  'plan_review', 'plan', 'apply_review', 'apply', 'escalate', 'complete',
];

const GROUP_LABELS = ['Preparation', 'Generation', 'Validation', 'Review', 'Deployment'];

const renderRail = (
  phases: PipelinePhase[],
  phaseStates: Record<string, 'pending' | 'active' | 'completed' | 'failed' | 'needs_input'> = {},
  currentPhase: PipelinePhase | null = null,
) => render(<PipelineRail phases={phases} currentPhase={currentPhase} phaseStates={phaseStates} />);

describe('PipelineRail configuration-management groups', () => {
  it('leaves a non-CM pipeline untouched', () => {
    renderRail(CORE_PHASES);

    for (const label of GROUP_LABELS) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
    expect(screen.queryByText('Configuration')).not.toBeInTheDocument();
    expect(screen.queryByText('Verification')).not.toBeInTheDocument();
  });

  it('lights Configuration and Verification for a CM-enabled pipeline', () => {
    renderRail([...CORE_PHASES, 'configure', 'verify']);

    expect(screen.getByText('Configuration')).toBeInTheDocument();
    expect(screen.getByText('Verification')).toBeInTheDocument();
    // The original five survive alongside them.
    for (const label of GROUP_LABELS) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
  });

  it('adds only the group whose phase the run actually reached', () => {
    renderRail([...CORE_PHASES, 'configure'], { configure: 'active' }, 'configure');

    expect(screen.getByText('Configuration')).toBeInTheDocument();
    expect(screen.queryByText('Verification')).not.toBeInTheDocument();
  });

  it('marks a completed configure phase as finished', () => {
    renderRail([...CORE_PHASES, 'configure', 'verify'], {
      configure: 'completed',
      verify: 'active',
    });

    // Both groups exist; the verification one is the live one (spinner icon).
    expect(screen.getByText('Configuration')).toBeInTheDocument();
    expect(document.querySelector('.animate-spin')).toBeTruthy();
  });

  it('tolerates undefined collections exactly as before', () => {
    // Cast on purpose: the component's defence exists FOR callers that leak
    // undefined through untyped seams, so the test must be able to lie.
    const leaky = { phases: undefined, phaseStates: undefined } as unknown as PipelineRailProps;
    render(<PipelineRail {...leaky} currentPhase={null} />);

    expect(screen.getByText('Preparation')).toBeInTheDocument();
    expect(screen.queryByText('Configuration')).not.toBeInTheDocument();
  });
});
