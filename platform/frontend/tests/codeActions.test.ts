// SPDX-License-Identifier: MPL-2.0
/**
 * T6 (t_919fb786) — buildQuickFixActions purity contract. The registration
 * wrapper is deliberately NOT exercised here (it needs the Monaco runtime);
 * monaco-editor is stubbed so importing the module never boots the bundle.
 */
import { describe, expect, it, vi } from 'vitest';

vi.mock('monaco-editor', () => ({
  languages: {},
  editor: {},
}));

import {
  buildQuickFixActions,
  COMMAND_FIX_WITH_AI,
  COMMAND_JUMP_TO_NEXT_ERROR,
  COMMAND_RUN_DETERMINISTIC_FIX,
  COMMAND_SHOW_STAGE_LOG,
} from '../ui/codeActions';
import type { CodeActionHandlers, DeterministicFix } from '../ui/codeActions';
import type { IMarkerData } from '../ui/diagnosticsMarkers';

const marker = (overrides: Partial<IMarkerData>): IMarkerData => ({
  severity: 8,
  startLineNumber: 1,
  startColumn: 1,
  endLineNumber: 1,
  endColumn: 2,
  message: 'Unexpected token',
  ...overrides,
});

const handlersWith = (fixes: DeterministicFix[]): CodeActionHandlers => ({
  getDeterministicFixes: () => fixes,
  onFixWithAI: () => undefined,
  onShowStageLog: () => undefined,
  onJumpToNextError: () => undefined,
});

describe('buildQuickFixActions', () => {
  const markers = [marker({})];

  it('returns [] when handlers are null or markers are missing', () => {
    expect(buildQuickFixActions('hcl', markers, null)).toEqual([]);
    expect(buildQuickFixActions('hcl', [], handlersWith([]))).toEqual([]);
    expect(buildQuickFixActions('hcl', null, handlersWith([]))).toEqual([]);
    expect(buildQuickFixActions('hcl', undefined, handlersWith([]))).toEqual([]);
  });

  it('marks ONLY deterministic fixes as preferred', () => {
    const actions = buildQuickFixActions(
      'hcl',
      markers,
      handlersWith([{ title: 'Re-run format stage', run: () => undefined }])
    );

    const deterministic = actions.filter((a) => a.command.id === COMMAND_RUN_DETERMINISTIC_FIX);
    expect(deterministic).toHaveLength(1);
    expect(deterministic[0].isPreferred).toBe(true);

    for (const action of actions) {
      if (action.command.id !== COMMAND_RUN_DETERMINISTIC_FIX) {
        expect(action.isPreferred).toBeUndefined();
      }
    }
  });

  it('offers a per-marker AI fix at EVERY severity, never preferred', () => {
    const mixed = [
      marker({ severity: 8, message: 'parse error in main.tf' }),
      marker({ severity: 4, message: 'deprecated attribute' }),
      marker({ severity: 2, message: 'formatting suggestion' }),
    ];
    const actions = buildQuickFixActions('ruby', mixed, handlersWith([]));
    const ai = actions.filter((a) => a.command.id === COMMAND_FIX_WITH_AI);

    expect(ai).toHaveLength(3);
    // Raw tool message embedded verbatim in the title (short messages intact).
    expect(ai[0].title).toContain('parse error in main.tf');
    expect(ai[1].title).toContain('deprecated attribute');
    expect(ai[2].title).toContain('formatting suggestion');
    for (const action of ai) {
      expect(action.title.startsWith('Fix with AI:')).toBe(true);
      expect(action.isPreferred).toBeUndefined();
      // The raw marker travels in the command arguments, untouched.
      expect(action.command.arguments[1]).toMatchObject({ severity: expect.any(Number) });
    }
  });

  it('always appends the navigation actions when markers exist', () => {
    const actions = buildQuickFixActions('hcl', markers, handlersWith([]));
    const tail = actions.slice(-2);
    expect(tail.map((a) => a.command.id)).toEqual([COMMAND_SHOW_STAGE_LOG, COMMAND_JUMP_TO_NEXT_ERROR]);
    expect(tail.map((a) => a.title)).toEqual(['Show stage log', 'Jump to next error']);
  });

  it('truncates long messages in the AI title without dropping the action', () => {
    const long = 'x'.repeat(200);
    const actions = buildQuickFixActions('hcl', [marker({ message: long })], handlersWith([]));
    const ai = actions.find((a) => a.command.id === COMMAND_FIX_WITH_AI);
    expect(ai).toBeDefined();
    expect((ai?.title ?? '').length).toBeLessThanOrEqual('Fix with AI: '.length + 60);
    // Full raw message still rides along for the handler.
    expect(ai?.command.arguments[0]).toBe(long);
  });

  it('tolerates malformed markers and misbehaving handlers', () => {
    const junk = [null, undefined, 'not-a-marker', marker({})] as unknown as IMarkerData[];
    const throwing: CodeActionHandlers = {
      getDeterministicFixes: () => {
        throw new Error('handler exploded');
      },
      onFixWithAI: () => undefined,
      onShowStageLog: () => undefined,
      onJumpToNextError: () => undefined,
    };
    const actions = buildQuickFixActions('hcl', junk, throwing);
    // Only the one real marker survives; the throwing fix handler degrades to
    // "no deterministic fix" instead of breaking the lightbulb.
    expect(actions.filter((a) => a.command.id === COMMAND_FIX_WITH_AI)).toHaveLength(1);
    expect(actions.filter((a) => a.command.id === COMMAND_RUN_DETERMINISTIC_FIX)).toHaveLength(0);
    expect(actions.some((a) => a.command.id === COMMAND_SHOW_STAGE_LOG)).toBe(true);
  });

  // T3: buildQuickFixActions is marker-driven and language-agnostic — any
  // registered language (ansible included) still gets the AI fix action.
  it('offers Fix with AI for ansible markers too (language-agnostic builder)', () => {
    const actions = buildQuickFixActions('ansible', [marker({})], handlersWith([]));
    const ai = actions.filter((a) => a.command.id === COMMAND_FIX_WITH_AI);
    expect(ai).toHaveLength(1);
    expect(ai[0].title.startsWith('Fix with AI:')).toBe(true);
    expect(ai[0].isPreferred).toBeUndefined();
    expect(actions.slice(-2).map((a) => a.command.id)).toEqual([COMMAND_SHOW_STAGE_LOG, COMMAND_JUMP_TO_NEXT_ERROR]);
  });

  it('drops malformed deterministic fixes but keeps valid ones', () => {
    const broken = [
      null,
      { title: '', run: () => undefined },
      { title: 'Re-run format stage', run: () => undefined },
    ] as unknown as DeterministicFix[];
    const actions = buildQuickFixActions('hcl', markers, handlersWith(broken));
    const deterministic = actions.filter((a) => a.command.id === COMMAND_RUN_DETERMINISTIC_FIX);
    expect(deterministic).toHaveLength(1);
    expect(deterministic[0].title).toBe('Re-run format stage');
  });
});
