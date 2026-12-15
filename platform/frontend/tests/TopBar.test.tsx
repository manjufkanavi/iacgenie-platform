// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R2 — the top-bar avatar never phones home.
 *
 * With no photo on the profile the bar used to hot-link an Unsplash portrait.
 * It now renders an initials tile on the brand gradient; a real avatarUrl still
 * renders the photo. No external image request survives in either branch.
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

import TopBar from '../layout/TopBar';
import { useAppStore } from '../store/useAppStore';

// Chrome furniture irrelevant to the avatar; the bar itself is what's under test.
vi.mock('../layout/OrgSwitcher', () => ({ __esModule: true, default: () => <div data-testid="org-switcher-stub" /> }));
vi.mock('../layout/ProjectDropdown', () => ({ __esModule: true, default: () => <div data-testid="project-dropdown-stub" /> }));
vi.mock('../layout/NotificationBell', () => ({ __esModule: true, default: () => <div data-testid="notification-bell-stub" /> }));
vi.mock('../components/ModelHealthPill', () => ({ __esModule: true, default: () => <div data-testid="model-health-stub" /> }));

const { openPaletteSpy } = vi.hoisted(() => ({ openPaletteSpy: vi.fn() }));
vi.mock('../components/CommandPalette', () => ({
  __esModule: true,
  openCommandPalette: (...args: unknown[]) => openPaletteSpy(...args),
}));

const renderBar = () =>
  render(
    <MemoryRouter initialEntries={['/']}>
      <TopBar onToggleMobileSidebar={vi.fn()} />
    </MemoryRouter>,
  );

const stubMatchMedia = () => {
  vi.stubGlobal(
    'matchMedia',
    vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  );
};

beforeEach(() => {
  vi.clearAllMocks();
  stubMatchMedia();
  useAppStore.setState({ user: null });
});

describe('TopBar avatar', () => {
  it('renders an initials tile — and NO external image — when the user has no photo', () => {
    useAppStore.setState({ user: { name: 'Ada Lovelace', email: 'ada@iacgenie.ai', avatarUrl: '' } });
    renderBar();

    expect(screen.queryByRole('img')).toBeNull();
    const tile = screen.getByTestId('top-bar-avatar-initials');
    expect(tile).toHaveTextContent('A');
    expect(tile.className).toContain('from-brand-primary');
    expect(tile.className).toContain('to-amber-500');
  });

  it('still renders the real photo when avatarUrl is set', () => {
    useAppStore.setState({
      user: { name: 'Ada Lovelace', email: 'ada@iacgenie.ai', avatarUrl: 'https://cdn.example.test/ada.png' },
    });
    renderBar();

    const img = screen.getByRole('img');
    expect(img).toHaveAttribute('src', 'https://cdn.example.test/ada.png');
    expect(screen.queryByTestId('top-bar-avatar-initials')).toBeNull();
  });

  it('falls back to the email local part when the display name is empty', () => {
    useAppStore.setState({ user: { name: '', email: 'grace@iacgenie.ai', avatarUrl: '' } });
    renderBar();
    expect(screen.getByTestId('top-bar-avatar-initials')).toHaveTextContent('G');
  });
});

describe('TopBar ⌘K search trigger (UX-R10)', () => {
  it('renders a visible Search... trigger with the ⌘K hint', () => {
    renderBar();
    const trigger = screen.getByTestId('top-bar-search-trigger');
    expect(trigger).toHaveTextContent('Search...');
    expect(trigger.querySelector('kbd')).toHaveTextContent('⌘K');
    expect(trigger.getAttribute('aria-label')).toContain('Search');
    expect(trigger).toHaveAttribute('aria-keyshortcuts', 'Meta+K Control+K');
  });

  it('opens the command palette through the imperative bridge', async () => {
    const user = userEvent.setup();
    renderBar();
    await user.click(screen.getByTestId('top-bar-search-trigger'));
    expect(openPaletteSpy).toHaveBeenCalledTimes(1);
  });
});
