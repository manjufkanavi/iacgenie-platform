// SPDX-License-Identifier: MPL-2.0
/**
 * T5 — ScmPanel presentational + wiring contract.
 *
 * Both services are mocked; what is asserted is the HONESTY of the panel:
 * commit button disabled without a message, commit click routes through
 * gitCommitService.commit and fires onCommitted, branch/ahead-behind/
 * changed-files show "unavailable" placeholders, and NO fake M/U file rows
 * are ever rendered (there is no backend status endpoint to source them from).
 */
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const listGitRepositories = vi.fn();
const commitMock = vi.fn();

vi.mock('../services/gitRepositoryService', () => ({
  gitRepositoryService: {
    listGitRepositories: (...args: unknown[]) => listGitRepositories(...args),
  },
}));

vi.mock('../services/gitCommitService', () => ({
  commit: (...args: unknown[]) => commitMock(...args),
}));

import ScmPanel from '../ui/ide/ScmPanel';

const REPOS = [
  {
    id: 'repo-1',
    projectId: 'proj-1',
    provider: 'github',
    repo_url: 'https://github.com/acme/infra.git',
    branch: 'main',
    access_token: '',
  },
  {
    id: 'repo-2',
    projectId: 'proj-1',
    provider: 'gitlab',
    repo_url: 'https://gitlab.com/acme/modules.git',
    branch: '',
    access_token: '',
  },
];

describe('ScmPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listGitRepositories.mockResolvedValue(REPOS);
  });

  it('renders the scm-panel root and loads repos via gitRepositoryService', async () => {
    render(<ScmPanel projectId="proj-1" />);
    expect(screen.getByTestId('scm-panel')).toBeInTheDocument();
    await waitFor(() => expect(listGitRepositories).toHaveBeenCalledWith('proj-1'));
    const select = screen.getByTestId('scm-repo-select') as HTMLSelectElement;
    expect(select.options).toHaveLength(2);
    expect(select.value).toBe('repo-1');
  });

  it('disables the Commit button while the message is empty', () => {
    render(<ScmPanel projectId="proj-1" />);
    expect(screen.getByTestId('scm-commit-button')).toBeDisabled();
  });

  it('enables + commits when a message is typed, then calls onCommitted', async () => {
    commitMock.mockResolvedValue({
      commit_id: 'cmt-1',
      commit_sha: 'abc1234',
      branch: 'main',
      repo_url: 'https://github.com/acme/infra.git',
      created_at: '2024-01-01T00:00:00',
    });
    const onCommitted = vi.fn();
    render(<ScmPanel projectId="proj-1" onCommitted={onCommitted} />);
    await waitFor(() => expect(listGitRepositories).toHaveBeenCalled());

    await userEvent.type(screen.getByTestId('scm-commit-message'), 'chore: tweak');
    const button = screen.getByTestId('scm-commit-button');
    expect(button).toBeEnabled();
    await userEvent.click(button);

    await waitFor(() => expect(commitMock).toHaveBeenCalledTimes(1));
    expect(commitMock).toHaveBeenCalledWith(
      'proj-1',
      expect.objectContaining({ message: 'chore: tweak', repoConfigId: 'repo-1' }),
    );
    await waitFor(() => expect(onCommitted).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByTestId('scm-note')).toHaveTextContent('committed abc1234'),
    );
  });

  it('surfaces an honest error note when the commit service fails', async () => {
    commitMock.mockRejectedValue(new Error('Failed to commit code'));
    render(<ScmPanel projectId="proj-1" onCommitted={vi.fn()} />);
    await waitFor(() => expect(listGitRepositories).toHaveBeenCalled());

    await userEvent.type(screen.getByTestId('scm-commit-message'), 'boom');
    await userEvent.click(screen.getByTestId('scm-commit-button'));

    await waitFor(() =>
      expect(screen.getByTestId('scm-note')).toHaveTextContent('Failed to commit code'),
    );
  });

  it('shows the active repo branch when exposed, else the honest placeholder', async () => {
    render(<ScmPanel projectId="proj-1" />);
    await waitFor(() => expect(listGitRepositories).toHaveBeenCalled());
    // repo-1 exposes branch "main"
    expect(screen.getByTestId('scm-branch-row')).toHaveTextContent('main');
    // switch to repo-2 which has no branch → placeholder
    await userEvent.selectOptions(screen.getByTestId('scm-repo-select'), 'repo-2');
    expect(screen.getByTestId('scm-branch-row')).toHaveTextContent(
      'branch — unavailable (workspace status endpoint pending)',
    );
  });

  it('renders honest "unavailable" placeholders and NEVER fabricates M/U rows', async () => {
    render(<ScmPanel projectId="proj-1" />);
    expect(screen.getByTestId('scm-changed-files')).toHaveTextContent(
      'changed files — unavailable (workspace status endpoint pending)',
    );
    expect(screen.getByTestId('scm-ahead-behind')).toHaveTextContent(
      'ahead/behind — unavailable (workspace status endpoint pending)',
    );
    // No fabricated file rows anywhere in the panel.
    expect(screen.queryByTestId('scm-file-row')).toBeNull();
    const panel = screen.getByTestId('scm-panel');
    expect(panel.textContent).not.toMatch(/\bM\b\s+.*\.(tf|yml|yaml|hcl)/);
    expect(panel.textContent).not.toContain('modified');
  });

  it('degrades honestly with no projectId', async () => {
    render(<ScmPanel />);
    expect(screen.getByTestId('scm-panel')).toBeInTheDocument();
    expect(screen.getByTestId('scm-repo-empty')).toBeInTheDocument();
    expect(listGitRepositories).not.toHaveBeenCalled();
    expect(screen.getByTestId('scm-commit-button')).toBeDisabled();
  });
});
