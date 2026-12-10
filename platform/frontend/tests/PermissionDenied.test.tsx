// SPDX-License-Identifier: MPL-2.0
/**
 * F8.4 — the honest denied state (§U0.4).
 *
 * The component's whole job is to tell the truth, so the suite reads the COPY,
 * not the CSS: what it admits, what it refuses to invent, and how it differs
 * when the client could not reach the abilities endpoint at all.
 */
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';

import PermissionDenied from '../components/ui/PermissionDenied';

describe('<PermissionDenied />', () => {
  it('states the refusal plainly and names the restricted action', () => {
    render(<PermissionDenied action="project:delete" />);

    const region = screen.getByTestId('permission-denied');
    expect(region).toBeInTheDocument();
    expect(region).toHaveAttribute('role', 'status');
    expect(screen.getByTestId('permission-denied-title')).toHaveTextContent(/do not have permission/i);
    expect(screen.getByTestId('permission-denied-action')).toHaveTextContent('project:delete');
    expect(screen.getByText(/not available to your account/i)).toBeInTheDocument();
  });

  it('names the unlocking role in the canonical vocabulary when it is known', () => {
    render(<PermissionDenied action="deployment:teardown" requiredRole="admin" />);

    expect(screen.getByText(/It requires Admin or higher\./)).toBeInTheDocument();
  });

  it('normalises a legacy role spelling instead of echoing it raw', () => {
    render(<PermissionDenied action="member:remove" requiredRole="Super Admin" />);

    expect(screen.getByText(/It requires Owner or higher\./)).toBeInTheDocument();
    expect(screen.queryByText(/Super Admin or higher/)).not.toBeInTheDocument();
  });

  it('never invents a requirement when none was supplied', () => {
    render(<PermissionDenied action="state:restore" />);

    expect(screen.queryByText(/requires .* or higher/i)).not.toBeInTheDocument();
  });

  it('says so when the denial was inferred rather than confirmed', () => {
    render(<PermissionDenied action="project:archive" certainty="unknown" />);

    const region = screen.getByTestId('permission-denied');
    expect(region).toHaveAttribute('data-certainty', 'unknown');
    expect(screen.getByText(/could not confirm your permissions/i)).toBeInTheDocument();
    // Honesty cuts both ways: an unconfirmed refusal must not claim authority.
    expect(screen.queryByText(/not available to your account/i)).not.toBeInTheDocument();
  });

  it('renders the caller-supplied description and heading verbatim', () => {
    render(
      <PermissionDenied
        action="license:deactivate"
        title="Licence management is restricted"
        description="Ask the workspace owner to deactivate it for you."
      />,
    );

    expect(screen.getByTestId('permission-denied-title')).toHaveTextContent('Licence management is restricted');
    expect(screen.getByTestId('permission-denied-description')).toHaveTextContent(
      'Ask the workspace owner to deactivate it for you.',
    );
  });

  it('works without any props (generic refusal, no fabricated detail)', () => {
    render(<PermissionDenied />);

    expect(screen.getByTestId('permission-denied-title')).toHaveTextContent(/do not have permission/i);
    expect(screen.queryByTestId('permission-denied-action')).not.toBeInTheDocument();
    expect(screen.queryByTestId('permission-denied-description')).not.toBeInTheDocument();
  });
});
