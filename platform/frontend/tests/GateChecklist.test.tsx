// SPDX-License-Identifier: MPL-2.0
/**
 * GateChecklist — the "silence is not a pass" contract (F7.11).
 *
 * Pins the fixed five-row spine, the verdict vocabulary, the on-demand disclosure
 * of denial reasons and the summary arithmetic. Pure presentation: the fixtures
 * below ARE the server payload shapes.
 */
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { fireEvent } from '@testing-library/react';

import GateChecklist from '../pipeline/GateChecklist';
import type { GateId, GateResult, GateVerdict } from '../services/remediationService';

const GATE_LABELS_IN_ORDER = [
  'Syntax & format',
  'Policy',
  'Semantic plan check',
  'Sandbox apply',
  'Dual-model critique',
];

const gate = (id: GateId, verdict: GateVerdict, reasons: string[] = []): GateResult => ({
  gate: id,
  verdict,
  reasons,
  ran_at: '2024-01-08T09:05:00Z',
});

const ALL_PASS: GateResult[] = (['g1', 'g2', 'g3', 'g4', 'critique'] as GateId[]).map((id) =>
  gate(id, 'pass')
);

const renderChecklist = (gates: GateResult[]) => render(<GateChecklist gates={gates} />);

describe('GateChecklist', () => {
  it('always renders the five gates in loop order', () => {
    const { container } = renderChecklist(ALL_PASS);
    const items = screen.getAllByRole('listitem');
    expect(items).toHaveLength(GATE_LABELS_IN_ORDER.length);

    const text = container.textContent ?? '';
    const positions = GATE_LABELS_IN_ORDER.map((label) => text.indexOf(label));
    positions.forEach((position) => expect(position).toBeGreaterThan(-1));
    for (let i = 1; i < positions.length; i += 1) {
      expect(positions[i]).toBeGreaterThan(positions[i - 1]);
    }
  });

  it('marks a gate the server never reported as pending, not missing', () => {
    renderChecklist([gate('g1', 'pass', ['clean'])]);

    expect(screen.getAllByRole('listitem')).toHaveLength(5);
    expect(screen.getAllByText('Not evaluated yet.')).toHaveLength(4);
    // Only the reported gate carries a Passed badge.
    expect(screen.getAllByText('Passed')).toHaveLength(1);
    expect(screen.getAllByText('Pending')).toHaveLength(4);
  });

  it('survives an empty (or absent) gate list', () => {
    renderChecklist([]);
    expect(screen.getAllByRole('listitem')).toHaveLength(5);
    expect(screen.getAllByText('Pending')).toHaveLength(5);
    expect(screen.getByText('0 of 5 gates passed')).toBeInTheDocument();
  });

  it('colours every verdict the runner can return', () => {
    renderChecklist([
      gate('g1', 'pass'),
      gate('g2', 'fail'),
      gate('g3', 'warn'),
      gate('g4', 'skipped'),
    ]);

    expect(screen.getByText('Passed').className).toContain('emerald');
    expect(screen.getByText('Failed').className).toContain('red');
    expect(screen.getByText('Warning').className).toContain('amber');
    expect(screen.getByText('Skipped').className).toContain('gray');
    // Pending pulses so "still queued" never reads as "finished".
    expect(screen.getByText('Pending').className).toContain('animate-pulse');
  });

  it('counts passes out of five and appends the failure tally', () => {
    renderChecklist([
      gate('g1', 'pass'),
      gate('g2', 'fail', ['public ingress opened']),
      gate('g3', 'pass'),
      gate('g4', 'pass'),
    ]);

    const summary = screen.getByText(/of 5 gates passed/);
    expect(summary.textContent).toContain('3 of 5 gates passed');
    expect(screen.getByText(', 1 failed').className).toContain('red');
  });

  it('reveals denial reasons only when the approver asks', () => {
    renderChecklist([gate('g2', 'fail', ['port 22 open to 0.0.0.0/0', 'missing tag: Owner'])]);

    const toggle = screen.getByRole('button', { name: 'Show Policy details' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('port 22 open to 0.0.0.0/0')).not.toBeInTheDocument();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('port 22 open to 0.0.0.0/0')).toBeInTheDocument();
    expect(screen.getByText('missing tag: Owner')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Hide Policy details' }));
    expect(screen.queryByText('port 22 open to 0.0.0.0/0')).not.toBeInTheDocument();
  });

  it('points aria-controls at the region it toggles', () => {
    renderChecklist([gate('g1', 'warn', ['policy bundle older than the patch'])]);
    const toggle = screen.getByRole('button', { name: /details/ });
    const regionId = toggle.getAttribute('aria-controls');
    expect(regionId).toBeTruthy();
    expect(document.getElementById(regionId as string)).not.toBeNull();
  });

  it('admits when a FAILED gate recorded no reasons', () => {
    renderChecklist([{ gate: 'g3', verdict: 'fail', reasons: [], ran_at: null }]);

    const toggle = screen.getByRole('button', { name: 'Show Semantic plan check details' });
    fireEvent.click(toggle);
    expect(screen.getByText('No reasons recorded.')).toBeInTheDocument();
    // Timestamp is unknown ⇒ an honest dash, never a fabricated time.
    expect(toggle.parentElement?.textContent).toContain('—');
  });

  it('offers no disclosure for a quiet pass', () => {
    renderChecklist([gate('g1', 'pass')]);
    expect(screen.queryByRole('button', { name: /details/ })).not.toBeInTheDocument();
  });

  it('appends unknown gate ids after the known spine, sorted for stability', () => {
    renderChecklist([
      gate('zz_custom' as GateId, 'fail', ['unknown gate']),
      gate('aa_extra' as GateId, 'pass'),
      gate('g1', 'pass'),
    ]);

    const ids = screen
      .getAllByRole('listitem')
      .map((item) => item.firstElementChild?.firstElementChild?.textContent);
    expect(ids).toEqual(['g1', 'g2', 'g3', 'g4', 'critique', 'aa_extra', 'zz_custom']);
  });
});
