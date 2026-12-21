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

// ---------------------------------------------------------------------------
// Card P4 (t_6a0e0d11) — CM lint advisories are non-blocking info items.
// ADDITIVE suite; nothing above is touched. Fences the regression where a CM
// lint advisory could acquire a blocking affordance: fix buttons belong to the
// Security group ONLY, so lint rows must never render a /Fix/ aria-label even
// when onFixProblem is supplied. The contrast case (a Security-source info in
// the same pane DOES get its Fix-with-AI button) proves the exclusion is
// deliberate group policy, not an accident of missing wiring.
// ---------------------------------------------------------------------------

const LINT_INFO_A: NormalizedProblem = {
  id: 'lint-1',
  severity: 'info',
  message: 'Prefer snake_case naming',
  source: 'eslint',
};

const LINT_INFO_B: NormalizedProblem = {
  id: 'lint-2',
  severity: 'info',
  message: 'Advisory: unused variable',
  source: 'ansible-lint',
};

const SEC_INFO: NormalizedProblem = {
  id: 'sec-info-1',
  severity: 'info',
  message: 'IAM policy allows wildcard action',
  source: 'trivy · AWS-0026',
};

describe('ProblemsPane — CM lint advisories are non-blocking info items', () => {
  it('lint sources classify into the Lint group', () => {
    expect(groupForSource('eslint')).toBe('Lint');
    expect(groupForSource('ansible-lint')).toBe('Lint');
    expect(groupForSource('cm-lint')).toBe('Lint');
  });

  it('renders lint advisories as info rows with NO fix affordance anywhere', () => {
    render(
      <ProblemsPane
        problems={[LINT_INFO_A, LINT_INFO_B]}
        open
        onToggle={() => undefined}
        onJump={() => undefined}
        onFixProblem={() => undefined}
      />
    );

    // Lint group header carries the count.
    expect(screen.getByText('Lint (2)')).toBeInTheDocument();

    // No fix affordance exists ANYWHERE in the pane - not per row, not header.
    const pane = screen.getByLabelText('Problems');
    const fixables = pane.querySelectorAll('[aria-label*="Fix"]');
    expect(fixables).toHaveLength(0);

    // Each row announces itself as an info item (non-blocking severity).
    expect(
      screen.getByRole('button', { name: `info: ${LINT_INFO_A.message}` })
    ).toHaveAttribute('aria-label', `info: ${LINT_INFO_A.message}`);
    expect(
      screen.getByRole('button', { name: `info: ${LINT_INFO_B.message}` })
    ).toHaveAttribute('aria-label', `info: ${LINT_INFO_B.message}`);

    // The infos count chip (sky badge) reflects 2; no testid exists for it,
    // so assert on the rendered text.
    expect(screen.getByText('2').className).toContain('sky');
    expect(screen.getByText('2 total')).toBeInTheDocument();
  });

  it('contrast: a Security-source info DOES get its Fix-with-AI affordance', () => {
    render(
      <ProblemsPane
        problems={[LINT_INFO_A, SEC_INFO]}
        open
        onToggle={() => undefined}
        onJump={() => undefined}
        onFixProblem={() => undefined}
      />
    );

    expect(screen.getByText('Lint (1)')).toBeInTheDocument();
    expect(screen.getByText('Security (1)')).toBeInTheDocument();
    // Security rows keep the P2c fix button; the lint row still has none.
    expect(
      screen.getByRole('button', { name: `Fix security problem with AI: ${SEC_INFO.message}` })
    ).toBeInTheDocument();
    const pane = screen.getByLabelText('Problems');
    const fixables = pane.querySelectorAll('[aria-label*="Fix"]');
    expect(fixables).toHaveLength(1);
    expect(fixables[0].getAttribute('aria-label')).toContain(SEC_INFO.message);
  });
});

// ---------------------------------------------------------------------------
// T6 (t_919fb786) — group classification gaps + the Lint group's no-fix
// contract (ADDITIVE suite; nothing above changes, P4 fence kept).
// ---------------------------------------------------------------------------

const COOKSTYLE_ROW: NormalizedProblem = {
  id: 'lint-cookstyle-0',
  severity: 'info',
  message: 'Line is longer than 80 characters',
  source: 'cookstyle',
};

const ANSIBLE_LINT_ROW: NormalizedProblem = {
  id: 'lint-ansible-0',
  severity: 'info',
  message: 'Playbook should use FQCN for module names',
  source: 'ansible-lint',
};

describe('groupForSource — T6 gaps', () => {
  it('classifies bare tofu as Validate and bare cookstyle as Lint', () => {
    expect(groupForSource('tofu')).toBe('Validate');
    expect(groupForSource('tofu')).not.toBe('Other');
    expect(groupForSource('cookstyle')).toBe('Lint');
    expect(groupForSource('ansible-lint')).toBe('Lint');
    expect(groupForSource('puppet-lint')).toBe('Lint');
    expect(groupForSource('checkov · CKV_X')).toBe('Security');
  });
});

describe('ProblemsPane — Lint group never offers fixes (T6/P4)', () => {
  it('renders NO fix buttons in the Lint group even with both callbacks supplied', () => {
    const onFixProblem = vi.fn();
    const onFixGroup = vi.fn();
    render(
      <ProblemsPane
        problems={[COOKSTYLE_ROW, ANSIBLE_LINT_ROW]}
        open
        onToggle={() => undefined}
        onJump={() => undefined}
        onFixProblem={onFixProblem}
        onFixGroup={onFixGroup}
      />
    );

    expect(screen.getByText('Lint (2)')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Fix all/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Fix with AI/ })).not.toBeInTheDocument();
    expect(onFixProblem).not.toHaveBeenCalled();
    expect(onFixGroup).not.toHaveBeenCalled();
  });

  it('keeps lint rows clickable for jumping (read-only advisory UX)', () => {
    const onJump = vi.fn();
    render(
      <ProblemsPane problems={[COOKSTYLE_ROW]} open onToggle={() => undefined} onJump={onJump} />
    );

    fireEvent.click(screen.getByRole('button', { name: `info: ${COOKSTYLE_ROW.message}` }));
    expect(onJump).toHaveBeenCalledWith(COOKSTYLE_ROW);
  });

  it('renders the absent-feeder case gracefully: no Lint header, no crash', () => {
    // Every advisory was dropped upstream (malformed payloads) — the pane must
    // show its empty state instead of a phantom "Lint (0)" group.
    render(
      <ProblemsPane
        problems={[]}
        open
        onToggle={() => undefined}
        onJump={() => undefined}
        onFixProblem={() => undefined}
        onFixGroup={() => undefined}
      />
    );

    expect(screen.getByText('No problems detected')).toBeInTheDocument();
    expect(screen.queryByText(/Lint \(/)).not.toBeInTheDocument();
  });
});
