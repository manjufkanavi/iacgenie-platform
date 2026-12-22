// SPDX-License-Identifier: MPL-2.0
/**
 * T4 — TrackConsole: tag pills colored per sketch `.tag.*` tokens, kind
 * recoloring (ok/warn/err), and auto-scroll-to-bottom on append.
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { ConsoleLine } from '../ui/workspace/TrackConsole';
import TrackConsole from '../ui/workspace/TrackConsole';

const LINES: ConsoleLine[] = [
  { tag: 'tofu', text: '$ tofu fmt -recursive ./tofu', kind: 'cmd' },
  { tag: 'tofu', text: '✓ formatted 3 files', kind: 'ok' },
  { tag: 'ansible', text: 'deploy ready', kind: 'warn' },
  { tag: 'chef', text: 'CKV advisory noted' },
  { tag: 'puppet', text: 'catalog compiled' },
  { tag: 'sys', text: 'tfstate outputs published', kind: 'err' },
];

describe('TrackConsole — tagging + kinds', () => {
  it('renders one console-line per entry with tag + kind data attributes', () => {
    render(<TrackConsole lines={LINES} />);
    const lines = screen.getAllByTestId('console-line');
    expect(lines).toHaveLength(LINES.length);
    expect(lines[0].getAttribute('data-tag')).toBe('tofu');
    expect(lines[0].getAttribute('data-kind')).toBe('cmd');
    expect(lines[3].getAttribute('data-kind')).toBe('');
    lines.forEach((line, i) => expect(line.textContent).toContain(LINES[i].text));
  });

  it('colors tag pills per sketch .tag.* tokens', () => {
    render(<TrackConsole lines={LINES} />);
    const pill = (tag: string) =>
      screen.getAllByTestId('console-line').find((l) => l.getAttribute('data-tag') === tag)!
        .firstElementChild as HTMLElement;
    expect(pill('tofu').style.color).toBe('var(--theme-info)');
    expect(pill('tofu').style.background).toBe('var(--theme-info-bg)');
    expect(pill('ansible').style.color).toBe('var(--theme-ok)');
    expect(pill('ansible').style.background).toBe('var(--theme-ok-bg)');
    expect(pill('chef').style.color).toBe('var(--theme-warn)');
    expect(pill('chef').style.background).toBe('var(--theme-warn-bg)');
    expect(pill('puppet').style.color).toBe('var(--syn-kw)');
    expect(pill('puppet').style.background).toBe('var(--theme-ai-soft)');
    expect(pill('sys').style.color).toBe('var(--theme-tx4)');
    expect(pill('sys').style.background).toBe('var(--theme-panel2)');
  });

  it('recolors messages by kind via tokens (ok/warn/err/cmd)', () => {
    render(<TrackConsole lines={LINES} />);
    const row = (i: number) => screen.getAllByTestId('console-line')[i];
    expect(row(1).style.color).toBe('var(--theme-ok)'); // ok
    expect(row(2).style.color).toBe('var(--theme-warn)'); // warn
    expect(row(5).style.color).toBe('var(--theme-err)'); // err
    expect(row(0).style.fontWeight).toBe('600'); // cmd emphasis
    expect(row(3).style.color).toBe('var(--theme-tx2)'); // unkinded default
  });

  it('renders an empty console container when there are no lines', () => {
    render(<TrackConsole lines={[]} />);
    expect(screen.getByTestId('track-console')).toBeInTheDocument();
    expect(screen.queryAllByTestId('console-line')).toHaveLength(0);
  });
});

describe('TrackConsole — auto-scroll', () => {
  it('scrolls to the bottom whenever lines are appended', () => {
    const { rerender } = render(<TrackConsole lines={LINES.slice(0, 2)} />);
    const el = screen.getByTestId('track-console');

    const scrollTopSetter = vi.fn();
    Object.defineProperty(el, 'scrollTop', {
      configurable: true,
      get: () => 0,
      set: scrollTopSetter,
    });

    rerender(<TrackConsole lines={LINES} />);
    expect(scrollTopSetter).toHaveBeenCalledTimes(1);
    expect(scrollTopSetter).toHaveBeenCalledWith(el.scrollHeight);
  });
});
