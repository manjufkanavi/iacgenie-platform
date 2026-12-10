// SPDX-License-Identifier: MPL-2.0
/**
 * U1.10 — one page, one <h1>.
 *
 * The audit caught Deployments and Developer Settings rendering NO title at all
 * in their "no project selected" branch (three near-duplicate snippets instead),
 * and Team Members echoing its own <h1> as a section <h2>. Every page now owns
 * its title through the house PageHeader, in every state.
 */
import React from 'react';
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

import DeploymentsPage from '../pages/DeploymentsPage';
import DeveloperSettingsPage from '../pages/DeveloperSettingsPage';
import TeamManagementPage from '../pages/TeamManagementPage';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { deploymentService } from '../services/deploymentService';
import { generationService } from '../services/generationService';
import { apiKeyService } from '../services/apiKeyService';
import { teamMemberService } from '../services/teamMemberService';

vi.mock('react-hot-toast', () => {
  const toastFn = Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() });
  // Both import styles exist in the codebase (`import toast` and `import { toast }`).
  return { default: toastFn, toast: toastFn };
});

vi.mock('../services/deploymentService', () => ({
  deploymentService: { listDeployments: vi.fn(), deleteDeployment: vi.fn() },
}));
vi.mock('../services/generationService', () => ({
  generationService: { listGenerations: vi.fn() },
}));
vi.mock('../services/apiKeyService', () => ({
  apiKeyService: { listApiKeys: vi.fn(), createApiKey: vi.fn(), revokeApiKey: vi.fn() },
}));
vi.mock('../services/teamMemberService', () => ({
  teamMemberService: {
    listTeamMembers: vi.fn(),
    inviteTeamMember: vi.fn(),
    removeTeamMember: vi.fn(),
    updateTeamMember: vi.fn(),
  },
}));

const PROJECT = { id: 'proj-1', name: 'Payments Platform', description: '' };

const renderPage = (element: React.ReactElement) =>
  render(<MemoryRouter initialEntries={['/']}>{element}</MemoryRouter>);

const h1Count = (container: HTMLElement): number => container.querySelectorAll('h1').length;

beforeEach(() => {
  vi.clearAllMocks();
  useAppStore.setState({ currentProject: PROJECT, user: null });
  useProjectStore.setState({ currentProjectId: PROJECT.id });
  (deploymentService.listDeployments as any).mockResolvedValue([]);
  (generationService.listGenerations as any).mockResolvedValue({ generations: [] });
  (apiKeyService.listApiKeys as any).mockResolvedValue([]);
  (teamMemberService.listTeamMembers as any).mockResolvedValue([]);
});

describe('exactly one <h1> per page, in every state', () => {
  it('DeploymentsPage keeps one title while populated', async () => {
    (deploymentService.listDeployments as any).mockResolvedValue([
      {
        id: 'dep-1',
        status: 'SUCCESS',
        provider: 'aws',
        region: 'us-east-1',
        generationId: 'gen-1',
        createdAt: '2026-12-01T10:00:00Z',
        logs: [],
      },
    ]);
    const { container } = renderPage(<DeploymentsPage />);
    await waitFor(() => expect(screen.getByText('dep-1')).toBeInTheDocument());
    expect(h1Count(container)).toBe(1);
    expect(screen.getByRole('heading', { level: 1, name: /deployments/i })).toBeInTheDocument();
  });

  it('DeploymentsPage still has its single <h1> with no project selected', () => {
    useProjectStore.setState({ currentProjectId: null });
    const { container } = renderPage(<DeploymentsPage />);
    expect(h1Count(container)).toBe(1);
    expect(screen.getByRole('heading', { level: 1, name: /deployments/i })).toBeInTheDocument();
    expect(screen.getByText(/no project selected/i)).toBeInTheDocument();
  });

  it('DeploymentsPage keeps one title when the fetch fails', async () => {
    (deploymentService.listDeployments as any).mockRejectedValue(new Error('backend exploded'));
    const { container } = renderPage(<DeploymentsPage />);
    await waitFor(() => expect(screen.getByRole('heading', { level: 4, name: /error loading deployments/i })).toBeInTheDocument());
    expect(h1Count(container)).toBe(1);
  });

  it('DeveloperSettingsPage keeps one title while populated', async () => {
    const { container } = renderPage(<DeveloperSettingsPage />);
    await waitFor(() => expect(screen.getByRole('heading', { level: 2, name: /api keys/i })).toBeInTheDocument());
    expect(h1Count(container)).toBe(1);
  });

  it('DeveloperSettingsPage still has its single <h1> with no project selected', () => {
    useAppStore.setState({ currentProject: null });
    const { container } = renderPage(<DeveloperSettingsPage />);
    expect(h1Count(container)).toBe(1);
    expect(screen.getByRole('heading', { level: 1, name: /developer settings/i })).toBeInTheDocument();
  });

  it('DeveloperSettingsPage keeps one title when the fetch fails', async () => {
    (apiKeyService.listApiKeys as any).mockRejectedValue(new Error('nope'));
    const { container } = renderPage(<DeveloperSettingsPage />);
    await waitFor(() => expect(screen.getByRole('heading', { level: 4, name: /error loading api keys/i })).toBeInTheDocument());
    expect(h1Count(container)).toBe(1);
  });

  it('TeamManagementPage does not repeat its title as a section heading', async () => {
    (teamMemberService.listTeamMembers as any).mockResolvedValue([
      { id: 'tm-1', email: 'ada@example.com', name: 'Ada', role: 'admin', status: 'active' },
    ]);
    const { container } = renderPage(<TeamManagementPage />);
    await waitFor(() => expect(screen.getByText('ada@example.com')).toBeInTheDocument());

    expect(h1Count(container)).toBe(1);
    const headings = Array.from(container.querySelectorAll('h1, h2')).map((node) => node.textContent?.trim());
    const titleOccurrences = headings.filter((text) => text === 'Team Members');
    expect(titleOccurrences).toHaveLength(1);
  });
});
