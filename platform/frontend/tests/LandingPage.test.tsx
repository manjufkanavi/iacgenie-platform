// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R2 — the hero's secondary CTA leads somewhere real.
 *
 * "Watch Demo" used to fire a fake "Demo coming soon" toast. It is now
 * "See How It Works" and scrolls to the existing #how-it-works anchor.
 */
import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

import LandingPage from '../pages/LandingPage';

// The typing animation is a timer-driven showroom piece; stub it out.
vi.mock('../landing/AnimatedCodeBlock', () => ({
  __esModule: true,
  default: () => <div data-testid="animated-code-stub" />,
}));

const renderLanding = () =>
  render(
    <MemoryRouter initialEntries={['/']}>
      <LandingPage onNavigate={vi.fn()} />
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

const scrollSpy = vi.fn();

beforeEach(() => {
  vi.clearAllMocks();
  stubMatchMedia();
  Object.defineProperty(Element.prototype, 'scrollIntoView', {
    configurable: true,
    writable: true,
    value: scrollSpy,
  });
});

afterEach(() => {
  delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
});

describe('hero secondary CTA (UX-R2)', () => {
  it('is relabelled "See How It Works" — the Watch Demo toast CTA is gone', () => {
    renderLanding();
    expect(screen.getByRole('button', { name: /see how it works/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /watch demo/i })).toBeNull();
  });

  it('scrolls to the #how-it-works anchor instead of firing a fake toast', async () => {
    renderLanding();
    await userEvent.click(screen.getByRole('button', { name: /see how it works/i }));

    expect(scrollSpy).toHaveBeenCalledTimes(1);
    expect(document.getElementById('how-it-works')).not.toBeNull();
    expect(screen.queryByText(/demo coming soon/i)).toBeNull();
  });
});

describe('UX-R6 — hero mesh and scroll-reveal wiring', () => {
  it('paints an ambient brand mesh behind the hero, decorative and dark-tuned', () => {
    renderLanding();
    const mesh = screen.getByTestId('hero-brand-mesh');
    expect(mesh).toHaveAttribute('aria-hidden', 'true');
    expect(mesh.className).toContain('pointer-events-none');
    expect(mesh.className).toContain('radial-gradient');
    expect(mesh.className).toContain('var(--color-brand-primary)');
    expect(mesh.className).toContain('#6366f1');
    expect(mesh.className).toContain('dark:opacity-');
  });

  it('renders every section through its reveal wrapper — nothing stranded in bare jsdom', () => {
    renderLanding();
    expect(screen.getByText('How Iacgenie Works')).toBeInTheDocument();
    expect(screen.getByText('Enterprise-Grade Features')).toBeInTheDocument();
    expect(screen.getByText('See The Difference')).toBeInTheDocument();
    expect(screen.getByText('Simple, Transparent Pricing')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /start free trial/i })).toBeInTheDocument();
  });
});
