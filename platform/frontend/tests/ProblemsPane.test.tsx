// SPDX-License-Identifier: MPL-2.0

import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import ProblemsPane from '../ui/ProblemsPane';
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
