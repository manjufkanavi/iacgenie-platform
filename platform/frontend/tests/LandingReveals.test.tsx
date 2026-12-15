// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R6 — marketing reveal/mesh wiring gate.
 *
 * jsdom never fires IntersectionObserver, so the animated path is pinned at
 * the source level (same posture as AuthLayout.test.tsx): the four below-fold
 * sections must compose <Reveal> with lib/motion's stagger(), the card hover
 * fixes must stay fixed, and the final-CTA mesh must be decorative. Runtime
 * degradation is covered by LandingPage.test.tsx.
 */
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { render, screen } from '@testing-library/react';

import FinalCTASection from '../landing/FinalCTASection';

const readSource = (relativePath: string): string =>
  readFileSync(resolve(process.cwd(), relativePath), 'utf8');

describe('UX-R6 landing wiring', () => {
  it('Features/HowItWorks/Comparison/Pricing reveal on scroll with stagger', () => {
    const sections = [
      'landing/FeaturesSection.tsx',
      'landing/HowItWorksSection.tsx',
      'landing/ComparisonSection.tsx',
      'landing/PricingSection.tsx',
    ];
    for (const file of sections) {
      const source = readSource(file);
      expect(source, `${file} Reveal import`).toMatch(/import Reveal from '\.\.\/components\/Reveal'/);
      expect(source, `${file} stagger import`).toMatch(/import \{ stagger \} from '\.\.\/lib\/motion'/);
      expect(source, `${file} stagger usage`).toMatch(/delay=\{stagger\(/);
    }
  });

  it('cards keep equal height inside their reveal wrappers and drop the dead hover class', () => {
    for (const file of ['landing/FeatureCard.tsx', 'landing/PricingCard.tsx']) {
      const source = readSource(file);
      expect(source, `${file} h-full`).toContain('h-full');
      expect(source, `${file} dead slate-350`).not.toContain('slate-350');
    }
  });

  it('final CTA paints the mesh decoratively and emphasises the single primary CTA', () => {
    render(<FinalCTASection />);
    const mesh = screen.getByTestId('cta-brand-mesh');
    expect(mesh).toHaveAttribute('aria-hidden', 'true');
    expect(mesh.className).toContain('pointer-events-none');
    expect(mesh.className).toContain('radial-gradient');

    const source = readSource('landing/FinalCTASection.tsx');
    expect(source).toContain('ring-2 ring-brand-primary-border');
  });

  it('AnimatedCodeBlock honors reduced motion and blinks a cursor Tailwind defines', () => {
    const source = readSource('landing/AnimatedCodeBlock.tsx');
    expect(source).toContain('prefers-reduced-motion: reduce');
    expect(source).toContain('animate-cursor-blink');
    expect(source).not.toContain('animate-blink');
  });
});
