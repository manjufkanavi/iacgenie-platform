// SPDX-License-Identifier: MPL-2.0

import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import ProblemsPane from '../ui/ProblemsPane';
import {
  cmAdvisoriesToProblems,
  cmLintSource,
  markerEligibleProblems,
} from '../ui/diagnosticsMarkers';
import type { CmLintAdvisory, NormalizedProblem } from '../ui/diagnosticsMarkers';

// ---------------------------------------------------------------------------
// Card F5 (t_5642a0b1) — CM lint-advisory ingestion point.
//
// The CM track runs ansible-lint / cookstyle / puppet-lint. Until a backend
// event carries their results (documented feeding contract: a future
// CM_ADVISORIES frame from the cm_stages SessionEventBridge, surfaced via
// the pipeline WebSocket), hosts may feed advisories through this pure
// mapper. These tests fence the three properties the card promises:
//   1. severity is ALWAYS 'info' (advisories never block);
//   2. source is '<tool>-lint' and classifies into the pane's Lint group;
//   3. advisories render with ZERO fix affordances even when onFixProblem is
//      present, and are never squiggled in the editor (fileScope=true).
// ADDITIVE suite; nothing pre-existing is touched.
// ---------------------------------------------------------------------------

const ADVISORIES: CmLintAdvisory[] = [
  {
    tool: 'ansible',
    message: 'Advisory: name[casing] mismatch in play title',
    file: 'site.yml',
    line: 3,
    column: 1,
    snippet: '- name: Copy files',
  },
  { tool: 'chef', message: 'Cookstyle: Line is too long' },
  { tool: 'puppet-lint', message: 'puppet-lint: trailing whitespace' },
  { tool: '', message: 'Advisory without a tool' },
];

describe('cmLintSource', () => {
  it('derives <tool>-lint and never doubles the suffix', () => {
    expect(cmLintSource('ansible')).toBe('ansible-lint');
    expect(cmLintSource('chef')).toBe('chef-lint');
    expect(cmLintSource('PUPPET')).toBe('puppet-lint');
    expect(cmLintSource('puppet-lint')).toBe('puppet-lint');
    expect(cmLintSource('ansible-lint')).toBe('ansible-lint');
  });

  it('falls back to cm-lint for empty/missing/garbage tools', () => {
    expect(cmLintSource('')).toBe('cm-lint');
    expect(cmLintSource('   ')).toBe('cm-lint');
    expect(cmLintSource(undefined)).toBe('cm-lint');
    expect(cmLintSource(null)).toBe('cm-lint');
    expect(cmLintSource(42 as unknown as string)).toBe('cm-lint');
  });
});

describe('cmAdvisoriesToProblems', () => {
  it('maps every advisory to an info-severity, Lint-grouped problem', () => {
    const problems = cmAdvisoriesToProblems(ADVISORIES);
    expect(problems).toHaveLength(4);
    for (const problem of problems) {
      expect(problem.severity).toBe('info');
      expect(problem.source).toMatch(/-lint$/);
      expect(problem.fileScope).toBe(true);
    }
    expect(problems.map((problem) => problem.source)).toEqual([
      'ansible-lint',
      'chef-lint',
      'puppet-lint',
      'cm-lint',
    ]);
  });

  it('preserves locator fields and trims messages; drops message-less entries', () => {
    const problems = cmAdvisoriesToProblems([
      { tool: 'ansible', message: '  Advisory: spaced  ', file: ' site.yml ', line: 3, column: 1, snippet: ' x ' },
      { tool: 'ansible', message: '   ' },
      { tool: 'ansible' },
      null as unknown as CmLintAdvisory,
      'not-an-object' as unknown as CmLintAdvisory,
    ]);
    expect(problems).toHaveLength(1);
    expect(problems[0].message).toBe('Advisory: spaced');
    expect(problems[0].file).toBe('site.yml');
    expect(problems[0].line).toBe(3);
    expect(problems[0].column).toBe(1);
    expect(problems[0].snippet).toBe(' x ');
  });

  it('collapses unusable locators to null instead of padding them', () => {
    const [problem] = cmAdvisoriesToProblems([
      // Finite numbers pass through untouched (same leniency as
      // securityFindingsToProblems; the marker layer clamps them). Only
      // non-numbers / NaN / blanks collapse to null.
      { tool: 'chef', message: 'x', file: '  ', line: Number.NaN, column: Number.POSITIVE_INFINITY, snippet: '' },
    ]);
    expect(problem.file).toBeNull();
    expect(problem.line).toBeNull();
    expect(problem.column).toBeNull();
    expect(problem.snippet).toBeNull();
  });

  it('is fail-safe on non-array input', () => {
    expect(cmAdvisoriesToProblems(null)).toEqual([]);
    expect(cmAdvisoriesToProblems(undefined)).toEqual([]);
    expect(cmAdvisoriesToProblems('ansible-lint' as unknown as CmLintAdvisory[])).toEqual([]);
  });

  it('keeps advisories out of the editor squiggles (fileScope contract)', () => {
    const problems = cmAdvisoriesToProblems(ADVISORIES);
    expect(markerEligibleProblems(problems)).toHaveLength(0);
  });
});

describe('ProblemsPane — CM lint advisories render as non-blocking Lint rows', () => {
  const problems: NormalizedProblem[] = cmAdvisoriesToProblems(ADVISORIES).map((problem, index) => ({
    ...problem,
    id: `cm-lint-${index}`,
  }));

  it('groups them under Lint with info rows and NO fix affordance anywhere', () => {
    render(
      <ProblemsPane
        problems={problems}
        open
        onToggle={() => undefined}
        onJump={() => undefined}
        // The P4 contract: fix callbacks are PRESENT, yet lint rows must not
        // acquire any affordance from them.
        onFixProblem={() => undefined}
        onFixGroup={() => undefined}
      />
    );

    expect(screen.getByText('Lint (4)')).toBeInTheDocument();
    const pane = screen.getByLabelText('Problems');
    expect(pane.querySelectorAll('[aria-label*="Fix"]')).toHaveLength(0);

    // Each row announces itself as a non-blocking info item.
    expect(
      screen.getByRole('button', { name: 'info: Advisory: name[casing] mismatch in play title' })
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'info: Cookstyle: Line is too long' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'info: puppet-lint: trailing whitespace' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'info: Advisory without a tool' })).toBeInTheDocument();

    // Locator renders with the derived source chip; infos badge counts all four.
    expect(screen.getByText('site.yml:3:1 (ansible-lint)')).toBeInTheDocument();
    expect(screen.getByText('4 total')).toBeInTheDocument();
    expect(screen.getByText('4').className).toContain('sky');
  });

  it('renders nothing extra when no advisories are supplied (absent prop path)', () => {
    render(
      <ProblemsPane
        problems={cmAdvisoriesToProblems(null)}
        open
        onToggle={() => undefined}
        onJump={() => undefined}
        onFixProblem={() => undefined}
      />
    );
    expect(screen.getByText('No problems detected')).toBeInTheDocument();
  });
});