// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R3 — Reveal: the entrance wrapper must NEVER hide content.
 *
 * Pinned here: children render in bare jsdom (no matchMedia /
 * IntersectionObserver), the reduced-motion path degrades to a plain element,
 * `as` + className pass through, and the animated path only starts hidden
 * when real observers exist to flip it visible.
 */
import { describe, expect, it, afterEach, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

import Reveal from '../components/Reveal';

const stubMatchMedia = (matches: boolean) => {
  vi.stubGlobal(
    'matchMedia',
    vi.fn().mockImplementation((query: string) => ({
      matches,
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

const stubIntersectionObserver = () => {
  vi.stubGlobal(
    'IntersectionObserver',
    vi.fn().mockImplementation(() => ({
      observe: vi.fn(),
      unobserve: vi.fn(),
      disconnect: vi.fn(),
      takeRecords: vi.fn(() => []),
    })),
  );
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('Reveal', () => {
  it('renders children immediately in bare jsdom — nothing is stranded hidden', () => {
    render(
      <Reveal className="reveal-host">
        <p>Dashboard body</p>
      </Reveal>,
    );

    expect(screen.getByText('Dashboard body')).toBeInTheDocument();
    const host = screen.getByText('Dashboard body').parentElement as HTMLElement;
    expect(host).toHaveClass('reveal-host');
    // Degraded path: no inline animation state whatsoever.
    expect(host.style.opacity).toBe('');
    expect(host.tagName).toBe('DIV');
  });

  it('degrades to a plain element under prefers-reduced-motion', () => {
    stubMatchMedia(true); // OS asks for reduced motion
    render(
      <Reveal as="section">
        <p>Calm content</p>
      </Reveal>,
    );

    const section = document.querySelector('section');
    expect(section).toBeInTheDocument();
    expect(screen.getByText('Calm content')).toBeInTheDocument();
    expect(section!.style.opacity).toBe('');
  });

  it('honours the `as` tag and className passthrough on the degraded path', () => {
    render(
      <Reveal as="section" className="mt-4">
        <p>x</p>
      </Reveal>,
    );
    expect(document.querySelector('section')?.className).toContain('mt-4');
  });

  it('starts hidden ONLY when observers exist (animated path)', () => {
    stubMatchMedia(false);
    stubIntersectionObserver();

    render(
      <Reveal>
        <p>Animated</p>
      </Reveal>,
    );

    const el = screen.getByText('Animated').closest('div') as HTMLElement;
    expect(el).toBeInTheDocument();
    // framer-motion applies the `hidden` variant inline until whileInView fires.
    expect(el.style.opacity).toBe('0');
  });
});
