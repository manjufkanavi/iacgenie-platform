// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R1 — BrandMark verify gate.
 *
 * The legacy letter-"T" logo tile is replaced everywhere by the shared
 * BrandMark: a rounded-lg brand-gradient tile with a white Sparkles glyph.
 * Sizes map to h-6/h-8/h-10 tiles; withWordmark renders the existing
 * "Iacgenie" wordmark. Assertions are class/DOM based because jsdom does
 * not run Tailwind (same posture as MobileTargets.test.tsx).
 */
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { render, screen } from '@testing-library/react';

import BrandMark from '../ui/BrandMark';

const readSource = (relativePath: string): string =>
  readFileSync(resolve(process.cwd(), relativePath), 'utf8');

describe('BrandMark tile', () => {
  it('renders the brand-gradient rounded-lg tile with a Sparkles glyph', () => {
    render(<BrandMark />);
    const tile = screen.getByTestId('brand-mark');
    expect(tile.className).toContain('rounded-lg');
    expect(tile.className).toContain('bg-gradient-to-br');
    expect(tile.className).toContain('from-brand-primary');
    expect(tile.className).toContain('to-amber-500');
    expect(tile.querySelector('svg.lucide-sparkles')).toBeInTheDocument();
  });

  it('maps sizes to h-6 / h-8 / h-10 tiles', () => {
    const { rerender } = render(<BrandMark size="sm" />);
    expect(screen.getByTestId('brand-mark').className).toContain('h-6');
    rerender(<BrandMark size="md" />);
    expect(screen.getByTestId('brand-mark').className).toContain('h-8');
    rerender(<BrandMark size="lg" />);
    expect(screen.getByTestId('brand-mark').className).toContain('h-10');
  });

  it('names itself for assistive tech when no wordmark is rendered', () => {
    render(<BrandMark />);
    const tile = screen.getByTestId('brand-mark');
    expect(tile).toHaveAttribute('role', 'img');
    expect(tile).toHaveAttribute('aria-label', 'Iacgenie');
  });

  it('stays decorative next to the wordmark and renders it', () => {
    render(<BrandMark withWordmark />);
    expect(screen.getByTestId('brand-mark')).toHaveAttribute('aria-hidden', 'true');
    expect(screen.getByText('Iacgenie')).toBeInTheDocument();
  });

  it('omits the wordmark by default', () => {
    render(<BrandMark />);
    expect(screen.queryByText('Iacgenie')).not.toBeInTheDocument();
  });

  it('merges caller classes onto tile and wordmark', () => {
    render(
      <BrandMark
        className="group-hover:scale-105 transition-transform duration-200"
        withWordmark
        wordmarkClassName="text-xl font-bold"
      />,
    );
    expect(screen.getByTestId('brand-mark').className).toContain('group-hover:scale-105');
    const wordmark = screen.getByText('Iacgenie');
    expect(wordmark.className).toContain('text-xl');
    expect(wordmark.className).toContain('font-bold');
    expect(wordmark.className).toContain('dark:text-slate-50');
  });
});

describe('legacy T tile is gone (UX-R1)', () => {
  const BRAND_SURFACES = ['layout/Sidebar.tsx', 'layout/Header.tsx', 'layout/LayoutShell.tsx'];

  it('no brand surface renders the letter-T tile anymore', () => {
    for (const file of BRAND_SURFACES) {
      const source = readSource(file);
      expect(source, `${file} must not keep the T tile`).not.toMatch(/^\s*T\s*$/m);
      expect(source, `${file} must use BrandMark`).toContain('BrandMark');
    }
  });

  it('the marketing header no longer gradients into red-500', () => {
    expect(readSource('layout/Header.tsx')).not.toContain('to-red-500');
  });

  it('the flat brand-primary tile class combo is retired from layout/', () => {
    for (const file of BRAND_SURFACES) {
      expect(readSource(file)).not.toContain(
        'bg-brand-primary flex items-center justify-center text-white font-bold',
      );
    }
  });
});
