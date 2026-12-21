// SPDX-License-Identifier: MPL-2.0
/**
 * T1 — ActivityBar (IDE Pro shell skeleton) standalone tests.
 * Presentational contract: 48px rail, per-item buttons with
 * data-testid="activity-item-<id>", aria-pressed active state, tooltip=label,
 * onSelect callback. No fetching, no store.
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { FileCode, Search, ShieldCheck } from 'lucide-react';
import ActivityBar from '../ui/ide/ActivityBar';

const ITEMS = [
  { id: 'explorer', icon: <FileCode size={18} />, label: 'Explorer' },
  {
    id: 'search',
    icon: <Search size={18} />,
    label: 'Search',
    badge: <span>3</span>,
  },
  { id: 'security', icon: <ShieldCheck size={18} />, label: 'Security' },
];

describe('ActivityBar', () => {
  it('renders the rail root and one button per item', () => {
    render(<ActivityBar items={ITEMS} activeId={null} onSelect={() => undefined} />);
    const bar = screen.getByTestId('activity-bar');
    expect(bar).toBeInTheDocument();
    expect(screen.getByTestId('activity-item-explorer')).toBeInTheDocument();
    expect(screen.getByTestId('activity-item-search')).toBeInTheDocument();
    expect(screen.getByTestId('activity-item-security')).toBeInTheDocument();
    expect(bar.querySelectorAll('button')).toHaveLength(3);
  });

  it('marks only the active item with aria-pressed=true', () => {
    render(<ActivityBar items={ITEMS} activeId="search" onSelect={() => undefined} />);
    expect(screen.getByTestId('activity-item-search')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('activity-item-explorer')).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('activity-item-security')).toHaveAttribute('aria-pressed', 'false');
  });

  it('supports a null activeId (nothing pressed)', () => {
    render(<ActivityBar items={ITEMS} activeId={null} onSelect={() => undefined} />);
    for (const item of ITEMS) {
      expect(screen.getByTestId(`activity-item-${item.id}`)).toHaveAttribute(
        'aria-pressed',
        'false',
      );
    }
  });

  it('calls onSelect with the clicked item id', async () => {
    const onSelect = vi.fn();
    render(<ActivityBar items={ITEMS} activeId="explorer" onSelect={onSelect} />);
    await userEvent.click(screen.getByTestId('activity-item-security'));
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect).toHaveBeenCalledWith('security');
  });

  it('exposes the label as tooltip (title + aria-label)', () => {
    render(<ActivityBar items={ITEMS} activeId={null} onSelect={() => undefined} />);
    expect(screen.getByTitle('Explorer')).toBeInTheDocument();
    expect(screen.getByLabelText('Search')).toBeInTheDocument();
  });

  it('renders an optional badge only on the item that supplies one', () => {
    render(<ActivityBar items={ITEMS} activeId={null} onSelect={() => undefined} />);
    expect(screen.getByTestId('activity-badge-search')).toHaveTextContent('3');
    expect(screen.queryByTestId('activity-badge-explorer')).toBeNull();
    expect(screen.queryByTestId('activity-badge-security')).toBeNull();
  });

  it('renders an empty rail without crashing when items is empty', () => {
    render(<ActivityBar items={[]} activeId={null} onSelect={() => undefined} />);
    expect(screen.getByTestId('activity-bar').querySelectorAll('button')).toHaveLength(0);
  });
});
