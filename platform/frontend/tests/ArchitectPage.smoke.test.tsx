// SPDX-License-Identifier: MPL-2.0
/**
 * Smoke test for the `/architect` page wrapper (F3.5): it must refuse to propose
 * against an unnamed project, then delegate to the stage once one is chosen.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

const harness = vi.hoisted(() => ({
  listProjects: vi.fn(),
  createArchitectSession: vi.fn(),
  selectOption: vi.fn(),
  listRecipes: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock('../services/projectService', () => ({
  projectService: { listProjects: harness.listProjects },
}));

vi.mock('../services/architectService', () => ({
  listRecipes: harness.listRecipes,
  createArchitectSession: harness.createArchitectSession,
  selectOption: harness.selectOption,
}));

vi.mock('react-hot-toast', () => ({
  default: { success: harness.toastSuccess, error: harness.toastError },
}));

import ArchitectPage from '../pages/ArchitectPage';
import { useProjectStore } from '../store/useProjectStore';

describe('ArchitectPage', () => {
  beforeEach(() => {
    harness.listProjects.mockReset().mockResolvedValue([
      { id: 'proj-a', name: 'Alpha', description: '' },
      { id: 'proj-b', name: 'Beta', description: '' },
    ]);
    harness.listRecipes.mockReset().mockResolvedValue([]);
    harness.createArchitectSession.mockReset();
    harness.selectOption.mockReset();
    useProjectStore.setState({ currentProjectId: null, currentProject: null });
  });

  it('offers a project picker when no project is active', async () => {
    render(
      <MemoryRouter>
        <ArchitectPage />
      </MemoryRouter>
    );

    expect(screen.getByTestId('architect-no-project')).toBeInTheDocument();
    const picker = await screen.findByTestId('architect-project-picker');
    await waitFor(() => expect(harness.listProjects).toHaveBeenCalled());
    expect(screen.getByRole('option', { name: 'Alpha' })).toBeInTheDocument();

    const user = userEvent.setup();
    await user.selectOptions(picker, 'proj-a');

    // Stage mounts for the chosen project and waits for a prompt.
    await waitFor(() => expect(screen.getByTestId('architect-stage')).toBeInTheDocument());
    expect(screen.getByTestId('propose-button')).toBeDisabled();
  });

  it('passes the active project straight through to the stage', async () => {
    useProjectStore.setState({ currentProjectId: 'proj-active' });
    render(
      <MemoryRouter>
        <ArchitectPage />
      </MemoryRouter>
    );

    await waitFor(() => expect(screen.getByTestId('architect-stage')).toBeInTheDocument());
    expect(screen.queryByTestId('architect-project-picker')).not.toBeInTheDocument();
    expect(harness.listProjects).not.toHaveBeenCalled();
  });
});
