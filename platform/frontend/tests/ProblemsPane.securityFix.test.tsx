// SPDX-License-Identifier: MPL-2.0
/**
 * P2c — ProblemsPane "Fix with AI" affordances (ADDITIVE suite).
 *
 * Proves the two new optional props are opt-in: without them the pane renders
 * byte-identically to pre-P2c; with them Security rows/groups gain small text
 * buttons that fire onFixProblem / onFixGroup without disturbing onJump.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import ProblemsPane from '../ui/ProblemsPane';
import type { NormalizedProblem } from '../ui/diagnosticsMarkers';

const SEC_A: NormalizedProblem = {
  id: 'sec-0',
  severity: 'error',
  message: 'S3 bucket is publicly read',
  file: 'main.tf',
  line: 1,
  source: 'checkov \u00b7 CKV_AWS_20',
};

const SEC_B: NormalizedProblem = {
  id: 'sec-1',
  severity: 'info',
  message: 'IAM policy allows wildcard action',
  file: 'iam.tf',
  line: 4,
  source: 'trivy \u00b7 AWS-0026',
};

const VALIDATE_ROW: NormalizedProblem = {
  id: 'prob-0',
  severity: 'error',
  message: 'Reference to undeclared input variable',
  file: 'zz_undefined.tf',
  line: 2,
  column: 11,
  source: 'opentofu',
};

describe('ProblemsPane — Fix-with-AI affordances', () => {
  it('renders NO fix buttons when onFixProblem/onFixGroup are omitted', () => {
    render(
      <ProblemsPane
        problems={[VALIDATE_ROW, SEC_A]}
        open
        onToggle={() => undefined}
        onJump={() => undefined}
      />
    );

    expect(screen.queryByText('Fix with AI')).not.toBeInTheDocument();
    expect(screen.queryByText('Fix all with AI')).not.toBeInTheDocument();
    // Existing structure intact.
    expect(screen.getByText('Validate (1)')).toBeInTheDocument();
    expect(screen.getByText('Security (1)')).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: `error: ${SEC_A.message}` })
    ).toBeInTheDocument();
  });

  it('adds a "Fix with AI" button to Security rows only, firing onFixProblem', () => {
    const onFixProblem = vi.fn();
    const onJump = vi.fn();
    render(
      <ProblemsPane
        problems={[VALIDATE_ROW, SEC_A]}
        open
        onToggle={() => undefined}
        onJump={onJump}
        onFixProblem={onFixProblem}
      />
    );

    // The Validate row gets none: exactly ONE fix button exists, for the security row.
    expect(screen.getAllByText('Fix with AI')).toHaveLength(1);
    expect(
      screen.queryByLabelText(`Fix security problem with AI: ${VALIDATE_ROW.message}`)
    ).not.toBeInTheDocument();

    // The Security row gets one.
    fireEvent.click(
      screen.getByRole('button', { name: `Fix security problem with AI: ${SEC_A.message}` })
    );
    expect(onFixProblem).toHaveBeenCalledTimes(1);
    expect(onFixProblem).toHaveBeenCalledWith(SEC_A);
    // Clicking the fix button does NOT trigger the row jump.
    expect(onJump).not.toHaveBeenCalled();
  });

  it('the row button itself still jumps for Security rows', () => {
    const onJump = vi.fn();
    render(
      <ProblemsPane
        problems={[SEC_A]}
        open
        onToggle={() => undefined}
        onJump={onJump}
        onFixProblem={() => undefined}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: `error: ${SEC_A.message}` }));
    expect(onJump).toHaveBeenCalledWith(SEC_A);
  });

  it('adds "Fix all with AI" to the Security group header, firing onFixGroup with the items', () => {
    const onFixGroup = vi.fn();
    const onJump = vi.fn();
    render(
      <ProblemsPane
        problems={[VALIDATE_ROW, SEC_A, SEC_B]}
        open
        onToggle={() => undefined}
        onJump={onJump}
        onFixProblem={() => undefined}
        onFixGroup={onFixGroup}
      />
    );

    const fixAll = screen.getByRole('button', {
      name: 'Fix all 2 security problems with AI',
    });
    fireEvent.click(fixAll);
    expect(onFixGroup).toHaveBeenCalledTimes(1);
    expect(onFixGroup).toHaveBeenCalledWith('Security', [SEC_A, SEC_B]);
    // Header label stays intact and clicking Fix-all never jumps.
    expect(screen.getByText('Security (2)')).toBeInTheDocument();
    expect(onJump).not.toHaveBeenCalled();
  });

  it('omits "Fix all with AI" when only onFixProblem is provided', () => {
    render(
      <ProblemsPane
        problems={[SEC_A]}
        open
        onToggle={() => undefined}
        onJump={() => undefined}
        onFixProblem={() => undefined}
      />
    );
    expect(screen.queryByText('Fix all with AI')).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Card T9 (A9) — Fix-with-AI survives the within-group severity re-sort.
// ADDITIVE test; nothing above is touched.
// ---------------------------------------------------------------------------

describe('ProblemsPane — T9: fix affordances survive the severity re-sort', () => {
  it('re-sorts Security rows error-first while both Fix-with-AI buttons keep their own problem', () => {
    const onFixProblem = vi.fn();
    const onJump = vi.fn();
    // Adversarial input order: info (trivy) BEFORE error (checkov).
    render(
      <ProblemsPane
        problems={[SEC_B, SEC_A]}
        open
        onToggle={() => undefined}
        onJump={onJump}
        onFixProblem={onFixProblem}
      />
    );

    // DOM order is severity-sorted: error row first.
    const rowIds = [...screen.getByLabelText('Problems').querySelectorAll('[data-testid^="problem-row-"]')].map(
      (el) => el.getAttribute('data-testid')
    );
    expect(rowIds).toEqual(['problem-row-sec-0', 'problem-row-sec-1']);

    // Both per-row fix buttons still exist.
    expect(screen.getAllByText('Fix with AI')).toHaveLength(2);

    // Each fires onFixProblem with its OWN problem object.
    fireEvent.click(screen.getByRole('button', { name: `Fix security problem with AI: ${SEC_A.message}` }));
    expect(onFixProblem).toHaveBeenLastCalledWith(SEC_A);
    fireEvent.click(screen.getByRole('button', { name: `Fix security problem with AI: ${SEC_B.message}` }));
    expect(onFixProblem).toHaveBeenLastCalledWith(SEC_B);

    // The row itself still jumps with its exact problem.
    fireEvent.click(screen.getByRole('button', { name: `error: ${SEC_A.message}` }));
    expect(onJump).toHaveBeenCalledWith(SEC_A);
  });
});
