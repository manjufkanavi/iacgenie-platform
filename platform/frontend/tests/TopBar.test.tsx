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
import { MemoryRouter } from 'react-router-dom';

import TopBar from '../layout/TopBar';
import { useAppStore } from '../store/useAppStore';

// Chrome furniture irrelevant to the avatar; the bar itself is what's under test.
vi.mock('../layout/OrgSwitcher', () => ({ __esModule: true, default: () => <div data-testid="org-switcher-stub" /> }));
vi.mock('../layout/ProjectDropdown', () => ({ __esModule: true, default: () => <div data-testid="project-dropdown-stub" /> }));
vi.mock('../layout/NotificationBell', () => ({ __esModule: true, default: () => <div data-testid="notification-bell-stub" /> }));
vi.mock('../components/ModelHealthPill', () => ({ __esModule: true, default: () => <div data-testid="model-health-stub" /> }));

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
