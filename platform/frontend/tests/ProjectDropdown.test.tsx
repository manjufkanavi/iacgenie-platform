// SPDX-License-Identifier: MPL-2.0
/**
 * P0.5 — the project dropdown must be self-disambiguating for legacy
 * duplicate rows while selection stays id-based.
 *
 * Follows tests/OrgSwitcher.test.tsx idioms: mock the service module, drive
 * the REAL store via useAppStore.setState (spies for the actions the
 * component's mount effect / clicks invoke), open the menu with a fireEvent
 * click on `top-bar-project-dropdown`, query inside the menu.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';

import ProjectDropdown from '../layout/ProjectDropdown';
import { useAppStore } from '../store/useAppStore';

vi.mock('../services/projectService', () => ({
  projectService: {
    listProjects: vi.fn(),
    createProject: vi.fn(),
    updateProject: vi.fn(),
    getProject: vi.fn(),
    deleteProject: vi.fn(),
  },
  extractDetailMessage: undefined,
}));

const DUP_A = { id: 'aaaa1111-0000-0000-0000-000000000001', name: 'prod-aws-platform', description: '' };
const DUP_B = { id: 'bbbb2222-0000-0000-0000-000000000002', name: 'prod-aws-platform', description: '' };
const UNIQUE = { id: 'cccc3333-0000-0000-0000-000000000003', name: 'edtech-prod-platform', description: '' };

const openMenu = async () => {
  fireEvent.click(screen.getByTestId('top-bar-project-dropdown'));
  return screen.findByRole('menu');
};

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  useAppStore.setState({
    projects: [],
    currentProject: null,
    isLoadingProjects: false,
    listProjects: vi.fn(),
    setCurrentProjectId: vi.fn(),
    navigate: vi.fn(),
  });
});

describe('disambiguated rendering', () => {
  it('renders duplicates suffixed and mutually distinct, uniques bare', async () => {
    useAppStore.setState({ projects: [DUP_A, DUP_B, UNIQUE] });
    render(<ProjectDropdown />);

    const menu = await openMenu();
    expect(within(menu).getByTestId(`project-option-${DUP_A.id}`)).toHaveTextContent(
      'prod-aws-platform · aaaa',
    );
    expect(within(menu).getByTestId(`project-option-${DUP_B.id}`)).toHaveTextContent(
      'prod-aws-platform · bbbb',
    );
    expect(within(menu).getByTestId(`project-option-${UNIQUE.id}`)).toHaveTextContent(
      'edtech-prod-platform',
    );
    // The unique row carries NO suffix.
    expect(within(menu).getByTestId(`project-option-${UNIQUE.id}`).textContent).toBe(
      'edtech-prod-platform',
    );
  });

  it('exposes the display name as a tooltip on every option', async () => {
    useAppStore.setState({ projects: [DUP_A, DUP_B, UNIQUE] });
    render(<ProjectDropdown />);

    const menu = await openMenu();
    expect(within(menu).getByTestId(`project-option-${DUP_A.id}`)).toHaveAttribute(
      'title',
      'prod-aws-platform · aaaa',
    );
    expect(within(menu).getByTestId(`project-option-${UNIQUE.id}`)).toHaveAttribute(
      'title',
      'edtech-prod-platform',
    );
  });
});

describe('selection stays id-based', () => {
  it('clicking a duplicate option calls setCurrentProjectId with the RAW id', async () => {
    const setCurrentProjectId = vi.fn();
    useAppStore.setState({ projects: [DUP_A, DUP_B], setCurrentProjectId });
    render(<ProjectDropdown />);

    const menu = await openMenu();
    fireEvent.click(within(menu).getByTestId(`project-option-${DUP_B.id}`));

    await waitFor(() =>
      expect(setCurrentProjectId).toHaveBeenCalledWith(DUP_B.id),
    );
  });
});

describe('trigger button', () => {
  it('shows the suffixed name when currentProject is one of the duplicates', () => {
    useAppStore.setState({ projects: [DUP_A, DUP_B, UNIQUE], currentProject: DUP_A });
    render(<ProjectDropdown />);

    const trigger = screen.getByTestId('top-bar-project-dropdown');
    expect(trigger).toHaveTextContent('prod-aws-platform · aaaa');
  });

  it('shows the bare name when currentProject is unique', () => {
    useAppStore.setState({ projects: [DUP_A, DUP_B, UNIQUE], currentProject: UNIQUE });
    render(<ProjectDropdown />);

    expect(screen.getByTestId('top-bar-project-dropdown')).toHaveTextContent(
      'edtech-prod-platform',
    );
  });
});
