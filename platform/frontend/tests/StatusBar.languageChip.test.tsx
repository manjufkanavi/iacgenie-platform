// SPDX-License-Identifier: MPL-2.0
/**
 * T2 — StatusBar language chip: renders the resolved language id, fires the
 * override click handler, and stays fully absent when the props are omitted
 * (no layout change for existing consumers).
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import StatusBar from '../ui/StatusBar';

describe('StatusBar — T2 language chip', () => {
  it('renders the chip with the language id when the language prop is set', () => {
    render(<StatusBar language="ruby" activeFile="recipes/default.rb" />);

    const chip = screen.getByTestId('ide-language-chip');
    expect(chip).toBeInTheDocument();
    expect(chip).toHaveTextContent('ruby');
    // The chip sits alongside (before) the active file name in the right segment.
    expect(screen.getByText('recipes/default.rb')).toBeInTheDocument();
  });

  it('fires onLanguageClick when the chip is clicked', () => {
    const onLanguageClick = vi.fn();
    render(<StatusBar language="ansible" onLanguageClick={onLanguageClick} />);

    fireEvent.click(screen.getByTestId('ide-language-chip'));
    expect(onLanguageClick).toHaveBeenCalledTimes(1);
  });

  it('renders no chip when language/onLanguageClick are absent', () => {
    render(<StatusBar activeFile="main.tf" />);

    expect(screen.queryByTestId('ide-language-chip')).toBeNull();
  });
});
