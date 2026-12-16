// SPDX-License-Identifier: MPL-2.0
/**
 * U1.13 — thumbs, not needles.
 *
 * Assertions are CLASS-BASED on purpose: jsdom does not run Tailwind, so a
 * measured bounding box would prove nothing. What we CAN pin durably is that
 * the audited controls carry the 44px floor utilities (relaxed again on `sm:`
 * so desktop density is untouched), that the phone bottom bar speaks the shared
 * glossary, and that the document declares a viewport.
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { render, screen } from '@testing-library/react';

import PromptCanvas from '../pipeline/PromptCanvas';
import AiChatPromptBar from '../ui/AiChatPromptBar';
import MobileNav from '../layout/MobileNav';
import { MOBILE_NAV_ITEM_LABELS } from '../constants/navigation';
import { useAppStore } from '../store/useAppStore';
import type { View } from '../types';

vi.mock('react-hot-toast', () => ({
  default: Object.assign((message: any) => message, { error: vi.fn(), success: vi.fn() }),
}));

const readSource = (relativePath: string): string =>
  readFileSync(resolve(process.cwd(), relativePath), 'utf8');

const classesOf = (element: Element | null): string => element?.getAttribute('class') ?? '';

const HAS_MOBILE_FLOOR = (className: string): boolean =>
  className.includes('min-h-[44px]') && className.includes('min-w-[44px]');

beforeEach(() => {
  vi.clearAllMocks();
  useAppStore.setState({ currentView: 'dashboard' as View });
});

describe('generator submit is thumb sized', () => {
  it('carries the 44px floor on the primary generate control', () => {
    render(
      <PromptCanvas
        prompt="stand up an S3 bucket"
        setPrompt={() => undefined}
        model="claude-sonnet"
        setModel={() => undefined}
        provider="aws"
        setProvider={() => undefined}
        onSubmit={() => undefined}
        isLoading={false}
        modelOptions={[{ value: 'claude-sonnet', label: 'Claude Sonnet' }]}
        providerOptions={[{ value: 'aws', label: 'AWS' }]}
      />,
    );

    const submit = screen.getByTestId('generator-submit-button');
    expect(submit).toBeInTheDocument();
    expect(classesOf(submit)).toContain('min-h-[44px]');
    expect(classesOf(submit)).toContain('min-w-[44px]');
    // Desktop density is restored above the phone breakpoint.
    expect(classesOf(submit)).toMatch(/sm:(min-h|min-w)-0/);
    expect(submit).toHaveAccessibleName('Generate');
  });

  it('covers the follow-up chat prompt submit too', () => {
    render(<AiChatPromptBar value="add a firewall rule" onChange={() => undefined} onSubmit={() => undefined} />);
    const submit = screen.getByTestId('prompt-bar-submit');
    expect(HAS_MOBILE_FLOOR(classesOf(submit))).toBe(true);
  });

  it('keeps small house buttons tappable on phones', () => {
    expect(readSource('ui/Button.tsx')).toMatch(/sm: '[^']*min-h-\[44px\][^']*sm:min-h-0/);
  });
});

describe('phone bottom bar', () => {
  const renderNav = (view: View) => {
    useAppStore.setState({ currentView: view });
    return render(<MobileNav />);
  };

  it('labels every destination with the shared glossary', () => {
    renderNav('dashboard');
    const nav = screen.getByRole('navigation', { name: /mobile navigation/i });

    const labels = Array.from(nav.querySelectorAll('button')).map((button) => button.textContent?.trim());
    expect(labels).toEqual([
      MOBILE_NAV_ITEM_LABELS.dashboard,
      MOBILE_NAV_ITEM_LABELS.generator,
      MOBILE_NAV_ITEM_LABELS.runs,
      MOBILE_NAV_ITEM_LABELS.drift,
      MOBILE_NAV_ITEM_LABELS.proposals,
      MOBILE_NAV_ITEM_LABELS.settings,
    ]);

    // Vocabulary regression guards: the old synonyms are gone.
    expect(nav.textContent).not.toMatch(/workflows?/i);
    expect(nav.textContent).toContain(MOBILE_NAV_ITEM_LABELS.runs);
    expect(nav.textContent).toContain(MOBILE_NAV_ITEM_LABELS.drift);
  });

  it('marks the active destination and keeps every target >= 44px', () => {
    renderNav('pipeline-dashboard');
    const active = screen.getByTestId('mobile-nav-runs');
    expect(active).toHaveAttribute('aria-current', 'page');

    for (const button of Array.from(screen.getByRole('navigation', { name: /mobile navigation/i }).querySelectorAll('button'))) {
      expect(button.className).toContain('min-h-[44px]');
    }
  });

  it('reserves room for the iOS home indicator', () => {
    renderNav('dashboard');
    const nav = screen.getByRole('navigation', { name: /mobile navigation/i });
    expect(nav.className).toContain('pb-[env(safe-area-inset-bottom)]');
  });
});

describe('document + layout hygiene', () => {
  it('declares a responsive viewport', () => {
    const html = readSource('index.html');
    expect(html).toMatch(/<meta[^>]+name=["']viewport["'][^>]+content=["'][^"']*width=device-width/);
  });

  it('introduces no fixed pixel widths that force sideways scrolling', () => {
    // A crude but durable tripwire: no `w-[NNNpx]` wider than the smallest phone.
    const offenders = ['layout/MobileNav.tsx', 'pages/UsageAnalyticsPage.tsx', 'pipeline/PromptCanvas.tsx']
      .flatMap((file) => {
        const source = readSource(file);
        return (source.match(/w-\[(?!max)(\d{3,})px\]/g) ?? []).map((match) => `${file}: ${match}`);
      });
    expect(offenders).toEqual([]);
  });
});
