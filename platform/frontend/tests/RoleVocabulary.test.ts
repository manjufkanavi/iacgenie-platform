// SPDX-License-Identifier: MPL-2.0
/**
 * U1.11 — the app agrees on what a role IS.
 *
 * Constants shape, legacy translation at the boundary (including the "never
 * crash, warn loudly" fallback), the Team page offering EXACTLY the four
 * canonical choices, and a tooltip that actually explains the role on
 * hover AND on keyboard focus.
 *
 * Written as `.ts` (createElement instead of JSX) so the vocabulary contract is
 * pinned without pulling a second rendering DSL into the suite.
 */
import { createElement } from 'react';
import { describe, expect, it, beforeEach, vi, afterEach } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

import {
  PERMISSION_HINTS,
  ROLES,
  ROLE_BY_VALUE,
  ROLE_TOOLTIPS,
  canManageTeam,
  normalizeRole,
  permissionHint,
  roleBlurb,
  roleLabel,
} from '../constants/roles';
import RoleTooltip from '../ui/RoleTooltip';
import TeamManagementPage from '../pages/TeamManagementPage';
import { useAppStore } from '../store/useAppStore';
import { teamMemberService } from '../services/teamMemberService';

vi.mock('react-hot-toast', () => ({
  default: Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() }),
}));
vi.mock('../services/teamMemberService', () => ({
  teamMemberService: {
    listTeamMembers: vi.fn(),
    inviteTeamMember: vi.fn(),
    removeTeamMember: vi.fn(),
    updateTeamMember: vi.fn(),
  },
}));

const CANONICAL_LABELS = ['Owner', 'Admin', 'Member', 'Viewer'];

beforeEach(() => {
  vi.clearAllMocks();
  useAppStore.setState({ currentProject: { id: 'proj-1', name: 'Payments', description: '' }, user: null });
  (teamMemberService.listTeamMembers as any).mockResolvedValue([]);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('the canonical matrix', () => {
  it('lists exactly owner, admin, member and viewer', () => {
    expect(ROLES.map((role) => role.value)).toEqual(['owner', 'admin', 'member', 'viewer']);
  });

  it('gives every role a label and a plain-language blurb', () => {
    for (const role of ROLES) {
      expect(role.label.trim()).not.toBe('');
      expect(role.blurb.trim().length).toBeGreaterThan(10);
      expect(ROLE_BY_VALUE[role.value]).toBeDefined();
    }
    expect(ROLE_BY_VALUE.owner.blurb).toContain('billing');
    expect(ROLE_BY_VALUE.admin.blurb).toMatch(/people|settings/i);
    expect(ROLE_BY_VALUE.member.blurb).toMatch(/infrastructure/i);
    expect(ROLE_BY_VALUE.viewer.blurb).toMatch(/read-only/i);
  });

  it('exports one tooltip string per role', () => {
    expect(Object.keys(ROLE_TOOLTIPS).sort()).toEqual(['admin', 'member', 'owner', 'viewer']);
    for (const role of ROLES) {
      expect(ROLE_TOOLTIPS[role.value]).toBe(role.blurb);
    }
  });
});

describe('normalizeRole translates legacy spellings at the boundary', () => {
  it('maps historic vocabulary onto the matrix', () => {
    expect(normalizeRole('Administrator')).toBe('admin');
    expect(normalizeRole('super user')).toBe('admin');
    expect(normalizeRole('SUPER_USER')).toBe('admin');
    expect(normalizeRole('Editor')).toBe('member');
    expect(normalizeRole('OWNER')).toBe('owner');
    expect(normalizeRole('guest')).toBe('viewer');
  });

  it('falls back to member and warns on junk — never throws', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    expect(normalizeRole('wizard-of-the-north')).toBe('member');
    expect(warn).toHaveBeenCalled();

    warn.mockClear();
    expect(normalizeRole(undefined)).toBe('member');
    expect(warn).toHaveBeenCalled();

    warn.mockClear();
    expect(normalizeRole('')).toBe('member');
    expect(warn).toHaveBeenCalled();
  });

  it('derives labels, blurbs and gates from the matrix', () => {
    expect(roleLabel('Administrator')).toBe('Admin');
    expect(roleBlurb('editor')).toBe(ROLE_BY_VALUE.member.blurb);
    expect(canManageTeam('Administrator')).toBe(true);
    expect(canManageTeam('member')).toBe(false);
    expect(permissionHint('manageTeam', 'member')).toBe(PERMISSION_HINTS.manageTeam);
    expect(permissionHint('manageTeam', 'admin')).toBeNull();
  });
});

describe('Team page speaks the matrix', () => {
  const openInviteModal = async () => {
    render(createElement(MemoryRouter, null, createElement(TeamManagementPage)));
    await userEvent.click(await screen.findByRole('button', { name: /invite member/i }));
    const dialog = await screen.findByRole('dialog');
    return within(dialog);
  };

  it('offers exactly the four canonical labels in the invite selector', async () => {
    const dialog = await openInviteModal();
    const select = dialog.getByTestId('invite-role-select') as HTMLSelectElement;
    const options = Array.from(select.options).map((option) => option.text);
    expect(options).toEqual(CANONICAL_LABELS);
    expect(Array.from(select.options).map((option) => option.value)).toEqual(ROLES.map((role) => role.value));
  });

  it('explains the selected role with its blurb', async () => {
    const dialog = await openInviteModal();
    const select = dialog.getByTestId('invite-role-select');
    await userEvent.selectOptions(select, 'admin');
    expect(dialog.getByText(ROLE_TOOLTIPS.admin)).toBeInTheDocument();
  });

  it('shows the role blurb instead of silently hiding gated controls', async () => {
    useAppStore.setState({ user: { name: 'Sam', email: 'sam@example.com', avatarUrl: '', roles: { global: 'member', projects: {} } } });
    render(createElement(MemoryRouter, null, createElement(TeamManagementPage)));

    const invite = (await screen.findByRole('button', { name: /invite member/i })) as HTMLButtonElement;
    expect(invite).toBeDisabled();
    await userEvent.hover(invite);
    await waitFor(() => expect(screen.getByRole('tooltip')).toHaveTextContent(PERMISSION_HINTS.manageTeam));
  });
});

describe('RoleTooltip', () => {
  it('reveals the blurb on hover and on keyboard focus', async () => {
    render(
      createElement(
        MemoryRouter,
        null,
        createElement(RoleTooltip, { role: 'viewer', children: createElement('button', null, 'Viewer') }),
      ),
    );

    const button = screen.getByRole('button', { name: 'Viewer' });
    const trigger = button.parentElement as HTMLElement; // the focusable wrapper
    expect(trigger).toHaveAttribute('tabindex', '0');
    const describedBy = trigger.getAttribute('aria-describedby');
    expect(describedBy).toBeTruthy();

    const tip = document.getElementById(describedBy as string);
    expect(tip).toHaveAttribute('role', 'tooltip');
    expect(tip).not.toBeVisible();

    await userEvent.hover(trigger);
    await waitFor(() => expect(tip).toBeVisible());
    expect(tip).toHaveTextContent(ROLE_TOOLTIPS.viewer);

    await userEvent.unhover(trigger);
    await waitFor(() => expect(tip).not.toBeVisible());

    trigger.focus();
    await waitFor(() => expect(tip).toBeVisible());
  });
});
