// SPDX-License-Identifier: MPL-2.0
/**
 * P3b (t_09bd9ab0) — iacgenieLight shape contract: standalone light theme on
 * base 'vs', same rule structure as iacgenieHclDark, GitHub-Light/Primer
 * syntax palette, light editor chrome colors.
 */
import { describe, expect, it, vi } from 'vitest';

// monaco-themes.ts only touches monaco.languages inside functions; a minimal
// stub keeps the real editor package out of this unit test.
vi.mock('monaco-editor', () => ({
  languages: {
    getLanguages: () => [],
    register: vi.fn(),
    setMonarchTokensProvider: vi.fn(),
  },
  editor: {},
}));

import { iacgenieHclDark, iacgenieLight } from '../ui/monaco-themes';

const ruleMap = (theme: typeof iacgenieLight): Record<string, string | undefined> =>
  Object.fromEntries(theme.rules.map((r) => [r.token as string, r.foreground]));

describe('iacgenieLight', () => {
  it('is a standalone light-based theme', () => {
    expect(iacgenieLight.base).toBe('vs');
    expect(iacgenieLight.inherit).toBe(true);
  });

  it('mirrors the iacgenieHclDark rule structure (same tokens, same order)', () => {
    expect(iacgenieLight.rules.map((r) => r.token)).toEqual(
      iacgenieHclDark.rules.map((r) => r.token),
    );
  });

  it('uses the approved Primer-tuned syntax palette', () => {
    const m = ruleMap(iacgenieLight);
    expect(m.keyword).toBe('cf222e');
    expect(m.string).toBe('0a3069');
    expect(m.comment).toBe('6e7781');
    expect(m.number).toBe('0550ae');
    expect(m.operator).toBe('cf222e');
    expect(m.reference).toBe('953800');
    expect(m.attribute).toBe('0550ae');
  });

  it('paints editor chrome from the light surface tokens', () => {
    expect(iacgenieLight.colors?.['editor.background']).toBe('#ffffff');
    expect(iacgenieLight.colors?.['editor.foreground']).toBe('#1f2328');
    expect(Object.keys(iacgenieLight.colors ?? {})).toEqual(
      Object.keys(iacgenieHclDark.colors ?? {}),
    );
  });
});