// SPDX-License-Identifier: MPL-2.0
/**
 * U1.5 — the danger zone moved to its own "Advanced" tab, gated by typed
 * confirmation, and it tells the truth about deletion (hard delete ⇒ no
 * restoration promises).
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import SettingsPage from '../pages/SettingsPage';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { projectDeletionCopy, SOFT_DELETE_ONLY_WORDS } from '../settings/dangerZoneCopy';
import { auditLogService } from '../services/auditLogService';

// Heavy, unrelated settings bodies are stubbed: this suite is about WHERE the
// dangerous buttons live, not about re-testing every settings panel offline.
vi.mock('../ModelConfigPanel', () => ({
  default: () => <div data-testid="stub-model-config-panel" />,
}));
vi.mock('../EditableProjectInfo', () => ({
  default: () => <div data-testid="stub-editable-project-info" />,
}));
vi.mock('../SettingsPanel', () => ({
  default: () => <div data-testid="stub-settings-panel" />,
}));
vi.mock('../settings/RepoConfigPanel', () => ({ default: () => <div data-testid="stub-repo-panel" /> }));
vi.mock('../settings/CloudCredentialsSettings', () => ({ default: () => <div /> }));
vi.mock('../forms/TeamMemberForm', () => ({ default: () => <div /> }));
vi.mock('../forms/IntegrationForm', () => ({ default: () => <div /> }));
vi.mock('../list-items/TeamMemberItem', () => ({ default: () => <div /> }));
vi.mock('../list-items/IntegrationItem', () => ({ default: () => <div /> }));
vi.mock('../services/auditLogService', () => ({
  auditLogService: { createAuditLog: vi.fn() },
}));

const PROJECT_NAME = 'Atlas Infra';

function renderSettingsAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/settings" element={<SettingsPage />} />
        <Route path="/settings/:tab" element={<SettingsPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  useAppStore.setState({
    currentProject: { id: 'proj-1', name: PROJECT_NAME } as any,
    projects: [{ id: 'proj-1', name: PROJECT_NAME }] as any,
  });
  useProjectStore.setState({ currentProjectId: 'proj-1' });
  globalThis.fetch = vi.fn(() =>
    Promise.resolve(new Response(JSON.stringify({}), { status: 200, headers: { 'content-type': 'application/json' } })),
  ) as any;
});

describe('danger zone placement', () => {
  it('offers an Advanced tab as the LAST settings tab', () => {
    renderSettingsAt('/settings/advanced');
    const nav = screen.getByTestId('settings-nav-tabs');
    const tabs = within(nav).getAllByRole('tab');
    expect(tabs[tabs.length - 1]).toHaveAttribute('data-testid', 'settings-nav-advanced');
    expect(screen.getByTestId('danger-zone-panel')).toBeInTheDocument();
  });

  it('keeps every destructive project control OUT of the AI Models tab', () => {
    renderSettingsAt('/settings/model-config');
    expect(screen.queryByTestId('danger-zone-panel')).not.toBeInTheDocument();
    expect(screen.queryByText('Danger Zone')).not.toBeInTheDocument();
    expect(screen.queryByTestId('danger-delete-button')).not.toBeInTheDocument();
    expect(screen.queryByTestId('danger-archive-button')).not.toBeInTheDocument();
    expect(screen.queryByText('Delete Project')).not.toBeInTheDocument();
    expect(screen.queryByText('Archive Project')).not.toBeInTheDocument();
  });

  it('explains itself when there is no project to act on', () => {
    useProjectStore.setState({ currentProjectId: null });
    useAppStore.setState({ currentProject: null });
    renderSettingsAt('/settings/advanced');
    expect(screen.getByTestId('danger-zone-unavailable')).toBeInTheDocument();
    expect(screen.queryByTestId('danger-delete-button')).not.toBeInTheDocument();
  });
});

describe('typed confirmation', () => {
  it('locks the confirm button until the project name is typed exactly', async () => {
    const user = userEvent.setup();
    renderSettingsAt('/settings/advanced');

    await user.click(screen.getByTestId('danger-delete-button'));

    const confirmButton = await screen.findByTestId('confirm-dialog-btn');
    expect(confirmButton).toBeDisabled();

    const input = screen.getByLabelText(/to confirm/i);
    await user.type(input, 'atlas infra');            // right words, wrong case
    expect(confirmButton).toBeDisabled();

    await user.clear(input);
    await user.type(input, ` ${PROJECT_NAME} `);      // padded — still not exact
    expect(confirmButton).toBeDisabled();

    await user.clear(input);
    await user.type(input, PROJECT_NAME);             // exact
    expect(confirmButton).toBeEnabled();
  });

  it('does the same for archiving', async () => {
    const user = userEvent.setup();
    renderSettingsAt('/settings/advanced');

    await user.click(screen.getByTestId('danger-archive-button'));
    const confirmButton = await screen.findByTestId('confirm-dialog-btn');
    expect(confirmButton).toBeDisabled();

    await user.type(screen.getByLabelText(/to confirm/i), PROJECT_NAME);
    expect(confirmButton).toBeEnabled();
  });
});

describe('deletion copy honesty', () => {
  it('says the delete is permanent and never mentions restoring', () => {
    const copy = projectDeletionCopy('hard');
    expect(copy.summary).toMatch(/permanently deletes/i);
    expect(copy.summary).toMatch(/cannot be undone/i);
    SOFT_DELETE_ONLY_WORDS.forEach((word) => {
      expect(copy.summary.toLowerCase()).not.toContain(word);
      expect(copy.confirmSentence(PROJECT_NAME).toLowerCase()).not.toContain(word);
    });
  });

  it('only offers restoration wording when soft delete is signalled', () => {
    const copy = projectDeletionCopy('soft');
    expect(copy.summary.toLowerCase()).toContain('restore');
    expect(copy.confirmSentence(PROJECT_NAME).toLowerCase()).toContain('restore');
  });

  it('renders the hard-delete sentence in the panel and the dialog', async () => {
    const user = userEvent.setup();
    renderSettingsAt('/settings/advanced');

    expect(screen.getByTestId('danger-delete-copy')).toHaveTextContent(/permanently deletes/i);
    expect(screen.getByTestId('danger-delete-copy')).not.toHaveTextContent(/restore/i);

    await user.click(screen.getByTestId('danger-delete-button'));
    expect(await screen.findByTestId('danger-modal-description')).toHaveTextContent(/cannot be undone/i);
    expect(screen.getByTestId('danger-modal-description')).not.toHaveTextContent(/restore/i);
  });

  it('calls the delete API only after an exact match', async () => {
    const user = userEvent.setup();
    const deleteSpy = vi.spyOn((await import('../services/projectService')).projectService, 'deleteProject')
      .mockResolvedValue(undefined as any);

    renderSettingsAt('/settings/advanced');
    await user.click(screen.getByTestId('danger-delete-button'));
    await user.type(screen.getByLabelText(/to confirm/i), 'nope');

    const confirmButton = screen.getByTestId('confirm-dialog-btn');
    fireEvent.click(confirmButton);
    await waitFor(() => expect(deleteSpy).not.toHaveBeenCalled());

    await user.clear(screen.getByLabelText(/to confirm/i));
    await user.type(screen.getByLabelText(/to confirm/i), PROJECT_NAME);
    fireEvent.click(screen.getByTestId('confirm-dialog-btn'));

    await waitFor(() => expect(deleteSpy).toHaveBeenCalledWith('proj-1'));
  });

  it('records the destructive action in the audit log (best effort)', async () => {
    const user = userEvent.setup();
    vi.spyOn((await import('../services/projectService')).projectService, 'deleteProject')
      .mockResolvedValue(undefined as any);
    (auditLogService.createAuditLog as any).mockResolvedValue({ id: 'log-1' });

    renderSettingsAt('/settings/advanced');
    await user.click(screen.getByTestId('danger-delete-button'));
    await user.type(screen.getByLabelText(/to confirm/i), PROJECT_NAME);
    fireEvent.click(screen.getByTestId('confirm-dialog-btn'));

    await waitFor(() =>
      expect(auditLogService.createAuditLog).toHaveBeenCalledWith('proj-1', expect.objectContaining({
        action: 'project.danger_action',
        resource: 'project',
      })),
    );
  });

  it('still deletes when the audit service explodes', async () => {
    const user = userEvent.setup();
    const deleteSpy = vi.spyOn((await import('../services/projectService')).projectService, 'deleteProject')
      .mockResolvedValue(undefined as any);
    (auditLogService.createAuditLog as any).mockRejectedValue(new Error('audit is down'));

    renderSettingsAt('/settings/advanced');
    await user.click(screen.getByTestId('danger-delete-button'));
    await user.type(screen.getByLabelText(/to confirm/i), PROJECT_NAME);
    fireEvent.click(screen.getByTestId('confirm-dialog-btn'));

    await waitFor(() => expect(deleteSpy).toHaveBeenCalledWith('proj-1'));
  });
});
