// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R10 — the sidebar active indicator is ONE element that slides between
 * nav items (framer-motion shared layout), not a static bar popping per item.
 * Exactly one indicator exists at a time, it sits inside the active item, and
 * collapsed mode keeps it.
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';

import Sidebar from '../layout/Sidebar';
import { useAppStore } from '../store/useAppStore';
import type { View } from '../types';

vi.mock('react-hot-toast', () => ({
  default: Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() }),
}));

const indicators = (): NodeListOf<Element> =>
  document.querySelectorAll('[data-testid="sidebar-active-indicator"]');

beforeEach(() => {
  useAppStore.setState({ currentView: 'dashboard' as View });
});

describe('UX-R10 sidebar active indicator', () => {
  it('renders exactly one indicator, inside the active item', () => {
    render(<Sidebar />);
    expect(indicators()).toHaveLength(1);
    const indicator = screen.getByTestId('sidebar-active-indicator');
    expect(indicator.parentElement).toContainElement(
      screen.getByTestId('sidebar-item-dashboard'),
    );
  });

  it('slides the single indicator to the newly active item', () => {
    render(<Sidebar />);
    act(() => {
      useAppStore.setState({ currentView: 'settings' as View });
    });
    expect(indicators()).toHaveLength(1);
    expect(screen.getByTestId('sidebar-active-indicator').parentElement).toContainElement(
      screen.getByTestId('sidebar-item-settings'),
    );
    expect(screen.getByTestId('sidebar-active-indicator').parentElement).not.toContainElement(
      screen.getByTestId('sidebar-item-dashboard'),
    );
  });

  it('keeps the indicator in collapsed mode', () => {
    render(<Sidebar isSidebarCollapsed />);
    expect(indicators()).toHaveLength(1);
  });
});
