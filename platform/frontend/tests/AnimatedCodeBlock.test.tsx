// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R6 — AnimatedCodeBlock typing gate.
 *
 * The typewriter is timer-driven JS (no framer-motion), so the progressive
 * path is driven with fake timers (same posture as SimulatedApplySection) and
 * the reduced-motion contract is pinned: calm mode renders the finished block
 * with zero timers, and the cursor uses the blink utility Tailwind defines.
 */
import { describe, expect, it, afterEach, vi } from 'vitest';
import { render, screen, act } from '@testing-library/react';

import AnimatedCodeBlock from '../landing/AnimatedCodeBlock';

const PROMPT = '$ generate "serverless API with DynamoDB on AWS"';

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

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('AnimatedCodeBlock (UX-R6)', () => {
  it('renders the finished block with zero timers under prefers-reduced-motion', () => {
    stubMatchMedia(true);
    const { container } = render(<AnimatedCodeBlock />);

    expect(screen.getByText(PROMPT)).toBeInTheDocument();
    expect(screen.getByText('AI analyzing request...')).toBeInTheDocument();
    expect(screen.getByText('✓ Configuring API Gateway')).toBeInTheDocument();
    expect(container.querySelector('pre')?.textContent).toContain('aws_lambda_function');
    // Complete on first paint: no blinking cursor, nothing left to type.
    expect(container.querySelector('.animate-cursor-blink')).toBeNull();
  });

  it('autoType={false} renders the finished block without timers', () => {
    stubMatchMedia(false);
    const { container } = render(<AnimatedCodeBlock autoType={false} />);

    expect(screen.getByText(PROMPT)).toBeInTheDocument();
    expect(screen.getByText('✓ Configuring API Gateway')).toBeInTheDocument();
    expect(container.querySelector('pre')).toBeInTheDocument();
  });

  it('types progressively and completes — one chain, stable deps', () => {
    stubMatchMedia(false);
    vi.useFakeTimers();
    const { container } = render(<AnimatedCodeBlock />);

    // Nothing on screen before the 500 ms kickoff.
    expect(screen.queryByText(/AI analyzing/)).toBeNull();

    act(() => {
      vi.advanceTimersByTime(500); // kickoff: the prompt line lands instantly
    });
    expect(screen.getByText(PROMPT)).toBeInTheDocument();
    expect(container.querySelector('.animate-cursor-blink')).toBeInTheDocument(); // still typing

    // Past the scripted end (~4.9 s): everything landed, cursor retired.
    act(() => {
      vi.advanceTimersByTime(10_000);
    });
    expect(screen.getByText('✓ Configuring API Gateway')).toBeInTheDocument();
    expect(container.querySelector('pre')?.textContent).toContain('aws_lambda_function');
    expect(container.querySelector('.animate-cursor-blink')).toBeNull();
  });
});
