// SPDX-License-Identifier: MPL-2.0
/**
 * U1.4 — ⌘K command palette.
 * Every entity source is mocked; the palette must stay usable (pages + actions)
 * even when a service explodes, and keyboard navigation must be deterministic.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import CommandPalette, {
  COMMAND_ACTIONS,
  INDEX_DEBOUNCE_MS,
  MAX_RECENTS,
  RECENTS_STORAGE_KEY,
  openCommandPalette,
} from '../components/CommandPalette';
import {
  buildEntityGroups,
  flattenScoredGroups,
  searchEntities,
  STATIC_PAGES,
} from '../services/entityIndex';

const { navigateSpy } = vi.hoisted(() => ({ navigateSpy: vi.fn() }));

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return { ...actual, useNavigate: () => navigateSpy };
});

const listProjects = vi.fn();
const getPipelines = vi.fn();
const listGenerations = vi.fn();

vi.mock('../services/projectService', () => ({ projectService: { listProjects: (...args: unknown[]) => listProjects(...args) } }));
vi.mock('../services/workflowService', () => ({ workflowService: { getPipelines: (...args: unknown[]) => getPipelines(...args) } }));
vi.mock('../services/generationService', () => ({
  generationService: { listGenerations: (...args: unknown[]) => listGenerations(...args) },
}));
vi.mock('../store/useProjectStore', () => ({
  useProjectStore: (selector: (state: { currentProjectId: string | null }) => unknown) =>
    selector({ currentProjectId: 'proj-1' }),
}));

const CANNED_PROJECTS = [
  { id: 'p-1', name: 'payments-platform', description: 'Checkout and payouts' },
  { id: 'p-2', name: 'edge-cache', description: null },
];
const CANNED_RUNS = [
  { id: 'r-1', name: 'eks-hardening', status: 'running', created_at: '2026-12-01T10:00:00Z' },
];
const CANNED_GENERATIONS = [
  { id: 'g-1', prompt: 'Add a NAT gateway to the VPC', status: 'COMPLETED', modelId: 'llama3', provider: 'ollama' },
];

const renderPalette = () =>
  render(
    <MemoryRouter>
      <CommandPalette />
    </MemoryRouter>
  );

const openPalette = async () => {
  renderPalette();
  fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
  await waitFor(() => expect(screen.getByTestId('command-palette')).toBeInTheDocument());
  return screen.getByTestId('command-palette-input');
};

const settleIndexing = async () => {
  // The palette indexes entities on a 150ms debounce; wait past it.
  await new Promise((resolve) => setTimeout(resolve, INDEX_DEBOUNCE_MS + 60));
};

describe('components/CommandPalette', () => {
  beforeEach(() => {
    localStorage.clear();
    navigateSpy.mockReset();
    listProjects.mockReset().mockResolvedValue(CANNED_PROJECTS);
    getPipelines.mockReset().mockResolvedValue({ success: true, data: { sessions: CANNED_RUNS, total: 1 } });
    listGenerations.mockReset().mockResolvedValue({ generations: CANNED_GENERATIONS });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('opens on Ctrl+K and closes on Escape', async () => {
    const input = await openPalette();
    expect(screen.getByTestId('command-palette-input')).toBe(input);

    fireEvent.keyDown(input, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByTestId('command-palette')).not.toBeInTheDocument());
  });

  it('opens through the imperative bridge used by the top-bar affordance', async () => {
    renderPalette();
    expect(screen.queryByTestId('command-palette')).not.toBeInTheDocument();
    openCommandPalette();
    await waitFor(() => expect(screen.getByTestId('command-palette')).toBeInTheDocument());
  });

  it('indexes projects, runs and generations into their own groups', async () => {
    await openPalette();
    await settleIndexing();

    await waitFor(() => expect(screen.getByTestId('palette-item-project:p-1')).toBeInTheDocument());
    expect(screen.getByTestId('palette-group-projects')).toBeInTheDocument();
    expect(screen.getByTestId('palette-group-runs')).toBeInTheDocument();
    expect(screen.getByTestId('palette-item-run:r-1')).toHaveTextContent('eks-hardening');
    expect(screen.getByTestId('palette-group-generations')).toBeInTheDocument();
    expect(listGenerations).toHaveBeenCalledWith('proj-1', undefined, 1, 10);
  });

  it('filters deterministically as the user types', async () => {
    const input = await openPalette();
    await settleIndexing();
    await waitFor(() => expect(screen.getByTestId('palette-item-project:p-1')).toBeInTheDocument());

    fireEvent.change(input, { target: { value: 'payment' } });
    await waitFor(() => expect(screen.getByTestId('palette-item-project:p-1')).toBeInTheDocument());
    expect(screen.queryByTestId('palette-item-project:p-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('palette-item-run:r-1')).not.toBeInTheDocument();

    // Same query, same order — repeatability is the point.
    fireEvent.change(input, { target: { value: '' } });
    const firstPass = flattenScoredGroups(searchEntities(buildEntityGroups({ projects: CANNED_PROJECTS }), '')).map((i) => i.id);
    const secondPass = flattenScoredGroups(searchEntities(buildEntityGroups({ projects: CANNED_PROJECTS }), '')).map((i) => i.id);
    expect(firstPass).toEqual(secondPass);
  });

  it('moves the selection with ArrowDown and activates exactly that row', async () => {
    const input = await openPalette();
    const rows = (): HTMLElement[] =>
      Array.from(screen.getByTestId('command-palette').querySelectorAll('[role="option"]')) as HTMLElement[];
    const activePosition = (): number =>
      rows().findIndex((row) => row.getAttribute('data-active') === 'true');

    // Top result activates first, and is remembered.
    expect(activePosition()).toBe(0);
    const topRowText = rows()[0].textContent;
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(navigateSpy).toHaveBeenCalledTimes(1);
    expect(navigateSpy.mock.calls[0][0]).toMatch(/^\//);
    expect(topRowText).toContain(JSON.parse(localStorage.getItem(RECENTS_STORAGE_KEY) as string)[0].title);
    await waitFor(() => expect(screen.queryByTestId('command-palette')).not.toBeInTheDocument());

    // Reopen (the recents row now leads) and step DOWN exactly once.
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    await waitFor(() => expect(screen.getByTestId('command-palette-input')).toBeInTheDocument());
    navigateSpy.mockClear();

    const reopenedInput = screen.getByTestId('command-palette-input');
    fireEvent.keyDown(reopenedInput, { key: 'ArrowDown' });
    const movedTo = activePosition();
    expect(movedTo).toBe(1);
    const movedRowText = rows()[movedTo].textContent;

    fireEvent.keyDown(reopenedInput, { key: 'Enter' });
    expect(navigateSpy).toHaveBeenCalledTimes(1);
    expect(navigateSpy.mock.calls[0][0]).toMatch(/^\//);

    const stored = JSON.parse(localStorage.getItem(RECENTS_STORAGE_KEY) as string);
    expect(stored).toHaveLength(1);
    expect(movedRowText).toContain(stored[0].title);
  });

  it('remembers recent activations, newest first and capped', async () => {
    const input = await openPalette();
    // ArrowUp from the top wraps to the very last result (an action shortcut).
    fireEvent.keyDown(input, { key: 'ArrowUp' });
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => expect(localStorage.getItem(RECENTS_STORAGE_KEY)).toBeTruthy());

    const stored = JSON.parse(localStorage.getItem(RECENTS_STORAGE_KEY) as string);
    const lastAction = COMMAND_ACTIONS[COMMAND_ACTIONS.length - 1];
    expect(stored).toHaveLength(1);
    expect(stored[0]).toMatchObject({ title: lastAction.title, href: lastAction.href });

    // Reopening surfaces the recents group.
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    await waitFor(() => expect(screen.getByTestId('palette-group-recents')).toBeInTheDocument());
    expect(screen.getByTestId('palette-group-recents')).toHaveTextContent(lastAction.title);

    // Hammering activations never grows the list past MAX_RECENTS.
    for (const page of STATIC_PAGES.slice(0, MAX_RECENTS + 2)) {
      if (!screen.queryByTestId('command-palette')) {
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
      }
      await waitFor(() => expect(screen.getByTestId(`palette-item-${page.id}`)).toBeInTheDocument());
      fireEvent.click(screen.getByTestId(`palette-item-${page.id}`));
      await waitFor(() => expect(screen.queryByTestId('command-palette')).not.toBeInTheDocument());
    }

    const capped = JSON.parse(localStorage.getItem(RECENTS_STORAGE_KEY) as string);
    expect(capped.length).toBeLessThanOrEqual(MAX_RECENTS);
    expect(new Set(capped.map((entry: { id: string }) => entry.id)).size).toBe(capped.length);
  });

  it('keeps pages and actions working when a service blows up', async () => {
    listProjects.mockRejectedValue(new Error('projects service is down'));
    getPipelines.mockRejectedValue(new Error('runs service is down'));
    listGenerations.mockRejectedValue(new Error('generations service is down'));

    await openPalette();
    await settleIndexing();

    expect(screen.getByTestId('palette-group-pages')).toBeInTheDocument();
    expect(screen.getByTestId('palette-group-actions')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByTestId('palette-group-projects')).not.toBeInTheDocument());
    expect(screen.getByTestId('palette-item-action:new-generation')).toBeInTheDocument();
  });

  it('caps every group at eight results', async () => {
    const many = Array.from({ length: 20 }, (_, index) => ({ id: `p-${index}`, name: `project-${index}` }));
    const groups = buildEntityGroups({ projects: many });
    const projects = groups.find((group) => group.id === 'projects');
    expect(projects?.items).toHaveLength(8);
    const searched = searchEntities(groups, 'project').find((group) => group.id === 'projects');
    expect(searched?.items).toHaveLength(8);
  });
});
