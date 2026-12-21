// SPDX-License-Identifier: MPL-2.0
/**
 * T7 — ⌘K palette IDE extension.
 *
 * Pins the ADDITIVE surface only: the optional `ideCommands` prop, the 'ide'
 * group, the `iacgenie:ide-command` event bridge, and the static catalog built
 * from STAGE_PIPELINES + fixed ids. The legacy palette behavior is pinned by
 * CommandPalette.test.tsx (untouched).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import CommandPalette, { IDE_COMMANDS, IDE_COMMAND_EVENT } from '../components/CommandPalette';
import { STAGE_PIPELINES, type ToolId } from '../constants/stagePipelines';
import type { EntityItem } from '../services/entityIndex';

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return { ...actual, useNavigate: () => vi.fn() };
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

const renderPaletteWithIde = (ideCommands?: EntityItem[]) =>
  render(
    <MemoryRouter>
      <CommandPalette ideCommands={ideCommands} />
    </MemoryRouter>
  );

const openPalette = async () => {
  fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
  await waitFor(() => expect(screen.getByTestId('command-palette')).toBeInTheDocument());
  return screen.getByTestId('command-palette-input');
};

describe('components/CommandPalette — T7 ide extension', () => {
  beforeEach(() => {
    localStorage.clear();
    listProjects.mockReset().mockResolvedValue([]);
    getPipelines.mockReset().mockResolvedValue({ success: true, data: { sessions: [], total: 0 } });
    listGenerations.mockReset().mockResolvedValue({ generations: [] });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders the ide group and bridges selection through iacgenie:ide-command', async () => {
    const received: string[] = [];
    const listener = (event: Event) => {
      received.push((event as CustomEvent<{ commandId: string }>).detail.commandId);
    };
    window.addEventListener(IDE_COMMAND_EVENT, listener);

    try {
      renderPaletteWithIde(IDE_COMMANDS);
      const input = await openPalette();
      expect(screen.getByTestId('palette-group-ide')).toBeInTheDocument();

      // Narrow the query so the target row survives the per-group cap.
      fireEvent.change(input, { target: { value: 'toggle terminal' } });
      await waitFor(() =>
        expect(screen.getByTestId('palette-item-view:toggle-terminal')).toBeInTheDocument()
      );
      fireEvent.click(screen.getByTestId('palette-item-view:toggle-terminal'));

      expect(received).toEqual(['view:toggle-terminal']);
      await waitFor(() =>
        expect(screen.queryByTestId('command-palette')).not.toBeInTheDocument()
      );
    } finally {
      window.removeEventListener(IDE_COMMAND_EVENT, listener);
    }
  });

  it('dispatches the exact event name and detail shape required by T9', async () => {
    expect(IDE_COMMAND_EVENT).toBe('iacgenie:ide-command');

    const seen: Array<{ commandId: string }> = [];
    const listener = (event: Event) => seen.push((event as CustomEvent).detail);
    window.addEventListener('iacgenie:ide-command', listener);

    try {
      renderPaletteWithIde([{ id: 'panel:scm', title: 'Show Source Control' }]);
      const input = await openPalette();
      expect(screen.getByTestId('palette-group-ide')).toBeInTheDocument();
      fireEvent.change(input, { target: { value: 'source control' } });
      fireEvent.click(screen.getByTestId('palette-item-panel:scm'));
      expect(seen).toEqual([{ commandId: 'panel:scm' }]);
    } finally {
      window.removeEventListener('iacgenie:ide-command', listener);
    }
  });

  it('static catalog covers the fixed ids and every STAGE_PIPELINES run-stage id', () => {
    const ids = new Set(IDE_COMMANDS.map((item) => item.id));

    for (const fixed of [
      'panel:explorer',
      'panel:search',
      'panel:scm',
      'panel:problems',
      'panel:security',
      'panel:ai',
      'view:toggle-terminal',
      'git:commit',
      'tofu:approve-apply',
      'scan:security',
    ]) {
      expect(ids.has(fixed)).toBe(true);
    }

    for (const tool of Object.keys(STAGE_PIPELINES) as ToolId[]) {
      for (const stage of STAGE_PIPELINES[tool]) {
        expect(ids.has(`stage:${tool}:${stage.id}`)).toBe(true);
      }
    }

    // Ids are unique inside the group (React keys + recents dedupe rely on it).
    expect(ids.size).toBe(IDE_COMMANDS.length);
  });

  it('without ideCommands the ide group never appears and nothing breaks', async () => {
    renderPaletteWithIde(undefined);
    await openPalette();

    expect(screen.getByTestId('palette-group-pages')).toBeInTheDocument();
    expect(screen.getByTestId('palette-group-actions')).toBeInTheDocument();
    expect(screen.queryByTestId('palette-group-ide')).not.toBeInTheDocument();

    // Legacy activation still works: top page row navigates normally.
    fireEvent.click(screen.getByTestId('palette-item-page:dashboard'));
    await waitFor(() =>
      expect(screen.queryByTestId('command-palette')).not.toBeInTheDocument()
    );
  });
});
