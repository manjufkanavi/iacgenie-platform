// SPDX-License-Identifier: MPL-2.0
/**
 * U1.10 — one modal implementation, honestly.
 *
 * The create-project flow used to ship its own `fixed inset-0 … z-50` overlay
 * with a private close button and no focus discipline. These assertions pin the
 * migrated behaviour (dialog semantics, focus moved IN, Escape closes, focus
 * handed BACK to the trigger) and grep the sources so the hand-rolled markup
 * cannot sneak back in.
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

import SettingsPage from '../pages/SettingsPage';
import { InterruptOverlay } from '../InterruptOverlay';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { projectService } from '../services/projectService';

vi.mock('react-hot-toast', () => {
  const toastFn = Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() });
  // Both import styles exist in the codebase (`import toast` and `import { toast }`).
  return { default: toastFn, toast: toastFn };
});

// Everything BELOW the create-project dialog is irrelevant furniture here.
vi.mock('../SettingsPanel', () => ({ default: () => <div data-testid="stub-settings-panel" /> }));
vi.mock('../EditableProjectInfo', () => ({ default: () => <div data-testid="stub-editable-project-info" /> }));
vi.mock('../forms/TeamMemberForm', () => ({ default: () => <div data-testid="stub-team-form" /> }));
vi.mock('../settings/RepoConfigPanel', () => ({ default: () => <div data-testid="stub-repo-panel" /> }));
vi.mock('../ModelConfigPanel', () => ({ default: () => <div data-testid="stub-model-config" /> }));
vi.mock('../list-items/TeamMemberItem', () => ({ default: () => <div /> }));
vi.mock('../settings/CloudCredentialsSettings', () => ({ default: () => <div /> }));
vi.mock('../forms/IntegrationForm', () => ({ default: () => <div /> }));
vi.mock('../list-items/IntegrationItem', () => ({ default: () => <div /> }));
vi.mock('../settings/DangerZonePanel', () => ({ default: () => <div /> }));
vi.mock('../services/projectService', () => ({ projectService: { createProject: vi.fn() } }));

const readSource = (relativePath: string): string =>
  readFileSync(resolve(process.cwd(), relativePath), 'utf8');

const OPEN_OVERLAY_PATTERNS = [/fixed\s+inset-0[^"']*z-/];

beforeEach(() => {
  vi.clearAllMocks();
  useAppStore.setState({ currentProject: null, projects: [] });
  useProjectStore.setState({ currentProjectId: null });
});

const renderSettings = async () => {
  render(
    <MemoryRouter initialEntries={['/settings/project']}>
      <SettingsPage />
    </MemoryRouter>,
  );
  const trigger = await screen.findByRole('button', { name: /create project/i });
  return trigger;
};

describe('create-project modal rides ui/Modal', () => {
  it('opens a real dialog labelled by its title', async () => {
    await renderSettings();
    await userEvent.click(screen.getByRole('button', { name: /create project/i }));

    const dialog = await screen.findByRole('dialog');
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    expect(within(dialog).getByRole('heading', { level: 2, name: /create new project/i })).toBeInTheDocument();
    expect(screen.getByLabelText(/project name/i)).toBeInTheDocument();
  });

  it('moves focus inside the dialog and hands it back to the trigger on Escape', async () => {
    const trigger = await renderSettings();
    trigger.focus();
    expect(document.activeElement).toBe(trigger);

    await userEvent.click(trigger);

    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true));

    await userEvent.keyboard('{Escape}');

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.activeElement).toBe(trigger);
  });

  it('keeps the dialog closable by a backdrop click', async () => {
    await renderSettings();
    await userEvent.click(screen.getByRole('button', { name: /create project/i }));

    const dialog = await screen.findByRole('dialog');
    // Click the dimmer, not the sheet.
    await userEvent.click(dialog.parentElement as HTMLElement);

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('submits through the house service when the name is filled in', async () => {
    (projectService.createProject as any).mockResolvedValue({ id: 'proj-9', name: 'Payments' });
    await renderSettings();
    await userEvent.click(screen.getByRole('button', { name: /create project/i }));

    await userEvent.type(screen.getByLabelText(/project name/i), 'Payments');
    await userEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: /create project/i }));

    await waitFor(() => expect(projectService.createProject).toHaveBeenCalled());
  });
});

describe('InterruptOverlay rides ui/Modal', () => {
  it('announces itself as a modal dialog and closes on Escape', async () => {
    const onClose = vi.fn();
    render(
      <InterruptOverlay
        visible
        reason="Apply touches production"
        sessionId="sess-1"
        onAction={vi.fn().mockResolvedValue(undefined)}
        onClose={onClose}
      />,
    );

    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    expect(within(dialog).getByRole('heading', { level: 2, name: /human review required/i })).toBeInTheDocument();

    await userEvent.keyboard('{Escape}');
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe('no hand-rolled overlays survive in the migrated files', () => {
  const MIGRATED_FILES = [
    'pages/SettingsPage.tsx',
    'InterruptOverlay.tsx',
    'settings/RepoConfigPanel.tsx',
    'ui/SSOModal.tsx',
    'pages/TeamManagementPage.tsx',
  ];

  it.each(MIGRATED_FILES)('%s delegates to ui/Modal', (file) => {
    const source = readSource(file);
    for (const pattern of OPEN_OVERLAY_PATTERNS) {
      expect(source.match(pattern), `${file} still hand-rolls an overlay`).toBeNull();
    }
    if (file !== 'pages/TeamManagementPage.tsx') {
      expect(source, `${file} must import the house primitive`).toMatch(/from '(\.\.?\/)*(ui\/)?Modal'/);
    }
  });

  it('leaves no orphaned backdrop markup behind', () => {
    for (const file of MIGRATED_FILES) {
      const source = readSource(file);
      expect(source).not.toMatch(/backdrop-blur-sm flex items-center justify-center/);
      expect(source).not.toContain('data-modal-backdrop');
    }
  });
});
