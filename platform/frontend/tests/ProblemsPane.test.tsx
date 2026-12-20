// SPDX-License-Identifier: MPL-2.0

import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import ProblemsPane, { groupForSource } from '../ui/ProblemsPane';
import type { NormalizedProblem } from '../ui/diagnosticsMarkers';

const ERR: NormalizedProblem = {
  id: 'prob-0',
  severity: 'error',
  message: 'Reference to undeclared input variable',
  file: 'zz_undefined.tf',
  line: 2,
  column: 11,
  snippet: '  value = var.nope',
  source: 'opentofu',
};

const WARN: NormalizedProblem = {
  id: 'prob-1',
  severity: 'warning',
  message: 'Deprecated attribute',
  file: 'main.tf',
  line: 7,
  source: 'validator',
};

const INFO: NormalizedProblem = {
  id: 'prob-2',
  severity: 'info',
  message: 'Formatting suggestion',
};

describe('ProblemsPane', () => {
  it('shows one badge per severity level plus the total', () => {
    render(<ProblemsPane problems={[ERR, WARN, INFO]} open onToggle={() => undefined} onJump={() => undefined} />);

    expect(screen.getByLabelText('Problems')).toBeInTheDocument();
    expect(screen.getByText('Problems')).toBeInTheDocument();
    // One badge per severity level, each carrying its own count.
    const badges = screen.getAllByText('1');
    expect(badges).toHaveLength(3);
    expect(badges[0].className).toContain('red');
    expect(badges[1].className).toContain('amber');
    expect(badges[2].className).toContain('sky');
    expect(screen.getByText('3 total')).toBeInTheDocument();
  });

  it('jumps with the exact problem object when a row is clicked', () => {
    const onJump = vi.fn();
    render(<ProblemsPane problems={[ERR, WARN]} open onToggle={() => undefined} onJump={onJump} />);

    fireEvent.click(screen.getByRole('button', { name: `error: ${ERR.message}` }));
    expect(onJump).toHaveBeenCalledTimes(1);
    expect(onJump).toHaveBeenCalledWith(ERR);

    fireEvent.click(screen.getByRole('button', { name: `warning: ${WARN.message}` }));
    expect(onJump).toHaveBeenLastCalledWith(WARN);
  });

  it('renders the locator and the snippet for the open row', () => {
    render(<ProblemsPane problems={[ERR]} open onToggle={() => undefined} onJump={() => undefined} />);

    expect(screen.getByText('zz_undefined.tf:2:11 (opentofu)')).toBeInTheDocument();
    // Testing library normalises whitespace, so query the trimmed snippet.
    expect(screen.getByText(((ERR.snippet as string).trim()))).toBeInTheDocument();
    expect(screen.getByTitle(ERR.message)).toBeInTheDocument();
  });

  it('omits missing locator parts instead of padding them', () => {
    render(<ProblemsPane problems={[INFO]} open onToggle={() => undefined} onJump={() => undefined} />);

    const row = screen.getByRole('button', { name: `info: ${INFO.message}` });
    expect(row.textContent).not.toContain(':');
    expect(row.textContent).not.toContain('undefined');
  });

  it('announces the empty state', () => {
    render(<ProblemsPane problems={[]} open onToggle={() => undefined} onJump={() => undefined} />);

    expect(screen.getByText('No problems detected')).toBeInTheDocument();
    expect(screen.queryAllByRole('button', { name: /^error:/ })).toHaveLength(0);
  });

  it('fires onToggle from the header and hides the body while collapsed', () => {
    const onToggle = vi.fn();
    render(<ProblemsPane problems={[ERR]} open={false} onToggle={onToggle} onJump={() => undefined} />);

    expect(screen.queryByText('No problems detected')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: `error: ${ERR.message}` })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Problems/ }));
    expect(onToggle).toHaveBeenCalledTimes(1);
  });
});

// ---------------------------------------------------------------------------
// P2b — source grouping (ADDITIVE suite; nothing above is touched)
// ---------------------------------------------------------------------------

const SEC_A: NormalizedProblem = {
  id: 'sec-0',
  severity: 'error',
  message: 'S3 bucket does not have server-side encryption configured',
  file: 'main.tf',
  line: 12,
  source: 'checkov · CKV_AWS_20',
};

const SEC_B: NormalizedProblem = {
  id: 'sec-1',
  severity: 'info',
  message: 'IAM policy allows wildcard action',
  file: 'iam.tf',
  line: 4,
  source: 'trivy · AWS-0026',
};

const LINT_ROW: NormalizedProblem = {
  id: 'lint-0',
  severity: 'warning',
  message: 'Prefer snake_case naming',
  source: 'eslint',
};

const OTHER_ROW: NormalizedProblem = {
  id: 'other-0',
  severity: 'info',
  message: 'Something uncategorized',
};

describe('groupForSource', () => {
  it('classifies known sources', () => {
    expect(groupForSource('opentofu')).toBe('Validate');
    expect(groupForSource('validator')).toBe('Validate');
    expect(groupForSource('tofu-validate')).toBe('Validate');
    expect(groupForSource('checkov · CKV_AWS_20')).toBe('Security');
    expect(groupForSource('trivy · AWS-0026')).toBe('Security');
    expect(groupForSource('trivy')).toBe('Security');
    expect(groupForSource('checkov')).toBe('Security');
    expect(groupForSource('eslint')).toBe('Lint');
    expect(groupForSource('tflint')).toBe('Lint');
    expect(groupForSource(undefined)).toBe('Other');
    expect(groupForSource('   ')).toBe('Other');
    expect(groupForSource('mystery')).toBe('Other');
  });
});

describe('ProblemsPane — source grouping', () => {
  it('renders fixed-order group headers with counts', () => {
    render(
      <ProblemsPane
        problems={[ERR, SEC_A, SEC_B, LINT_ROW, OTHER_ROW, WARN]}
        open
        onToggle={() => undefined}
        onJump={() => undefined}
      />
    );

    // Validate (opentofu + validator), Security (checkov + trivy), Lint, Other.
    expect(screen.getByText('Validate (2)')).toBeInTheDocument();
    expect(screen.getByText('Security (2)')).toBeInTheDocument();
    expect(screen.getByText('Lint (1)')).toBeInTheDocument();
    expect(screen.getByText('Other (1)')).toBeInTheDocument();

    // Fixed emission order: Validate → Security → Lint → Other.
    const validateHeader = screen.getByText('Validate (2)');
    const securityHeader = screen.getByText('Security (2)');
    const lintHeader = screen.getByText('Lint (1)');
    const otherHeader = screen.getByText('Other (1)');
    const following = Node.DOCUMENT_POSITION_FOLLOWING;
    expect(validateHeader.compareDocumentPosition(securityHeader) & following).toBeTruthy();
    expect(securityHeader.compareDocumentPosition(lintHeader) & following).toBeTruthy();
    expect(lintHeader.compareDocumentPosition(otherHeader) & following).toBeTruthy();

    // Header badges + total remain untouched by grouping.
    expect(screen.getByText('6 total')).toBeInTheDocument();
  });

  it('skips empty groups', () => {
    render(<ProblemsPane problems={[ERR]} open onToggle={() => undefined} onJump={() => undefined} />);
    expect(screen.getByText('Validate (1)')).toBeInTheDocument();
    expect(screen.queryByText(/Security \(/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Lint \(/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Other \(/)).not.toBeInTheDocument();
  });

  it('jumps with the exact problem object from inside a group', () => {
    const onJump = vi.fn();
    render(
      <ProblemsPane problems={[ERR, SEC_A, LINT_ROW, OTHER_ROW]} open onToggle={() => undefined} onJump={onJump} />
    );

    fireEvent.click(screen.getByRole('button', { name: `error: ${SEC_A.message}` }));
    expect(onJump).toHaveBeenCalledWith(SEC_A);

    fireEvent.click(screen.getByRole('button', { name: `warning: ${LINT_ROW.message}` }));
    expect(onJump).toHaveBeenLastCalledWith(LINT_ROW);
  });
});
