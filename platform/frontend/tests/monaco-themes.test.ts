// SPDX-License-Identifier: MPL-2.0
/**
 * T6 (t_919fb786) — Ruby/Puppet Monarch tokenizers + extension mapping.
 *
 * monaco-themes.ts only touches monaco.languages inside register* functions;
 * a small STATEFUL stub keeps the real editor package out of this unit test
 * while still letting us pin the idempotency guard of the register functions.
 */
import { describe, expect, it, vi } from 'vitest';

const monacoStub = vi.hoisted(() => ({
  languages: [] as Array<{ id: string }>,
  monarchRegistrations: [] as string[],
}));

vi.mock('monaco-editor', () => ({
  languages: {
    getLanguages: () => monacoStub.languages,
    register: vi.fn((desc: { id: string }) => {
      monacoStub.languages.push(desc);
    }),
    setMonarchTokensProvider: vi.fn((languageId: string) => {
      monacoStub.monarchRegistrations.push(languageId);
    }),
  },
  editor: {},
}));

import {
  PUPPET_TOKENIZER,
  RUBY_TOKENIZER,
  getLanguageFromExtension,
  iacgenieHclDark,
  registerPuppetLanguage,
  registerRubyLanguage,
} from '../ui/monaco-themes';
import type { GeneratedFile } from '../types';

const file = (name: string): GeneratedFile => ({ name, language: '', content: '' });

describe('getLanguageFromExtension — T6 CM manifests', () => {
  it('maps .rb to ruby and .pp to puppet', () => {
    expect(getLanguageFromExtension(file('recipes/default.rb'))).toBe('ruby');
    expect(getLanguageFromExtension(file('site.pp'))).toBe('puppet');
  });

  it('lowercases the extension before mapping', () => {
    expect(getLanguageFromExtension(file('Cookbook.RB'))).toBe('ruby');
    expect(getLanguageFromExtension(file('NODE.PP'))).toBe('puppet');
  });

  it('keeps yaml/tf mappings intact', () => {
    expect(getLanguageFromExtension(file('playbook.yml'))).toBe('yaml');
    expect(getLanguageFromExtension(file('playbook.yaml'))).toBe('yaml');
    expect(getLanguageFromExtension(file('main.tf'))).toBe('hcl');
  });

  it('falls back to hcl for unknown or blank names', () => {
    expect(getLanguageFromExtension(file('mystery.xyz'))).toBe('hcl');
    expect(getLanguageFromExtension(file('noextension'))).toBe('hcl');
    expect(getLanguageFromExtension(file(''))).toBe('hcl');
  });
});

// ---------------------------------------------------------------------------
// Tokenizer structure
// ---------------------------------------------------------------------------

type MonarchRule = Array<RegExp | string | object>;

const collectTokenClasses = (tokenizer: Record<string, MonarchRule[]>): Set<string> => {
  const classes = new Set<string>();
  for (const rules of Object.values(tokenizer)) {
    for (const rule of rules) {
      const action = rule[1];
      if (typeof action === 'string') {
        classes.add(action);
      } else if (action && typeof action === 'object') {
        const token = (action as { token?: unknown }).token;
        if (typeof token === 'string') classes.add(token);
      }
    }
  }
  return classes;
};

const themeTokenKeys = new Set(iacgenieHclDark.rules.map((rule) => String(rule.token)));

describe('RUBY_TOKENIZER', () => {
  it('uses the .ruby token postfix', () => {
    expect(RUBY_TOKENIZER.tokenPostfix).toBe('.ruby');
  });

  it('declares the Ruby keyword set', () => {
    const keywords = (RUBY_TOKENIZER.keywords ?? []) as string[];
    expect(keywords).toContain('def');
    expect(keywords).toContain('class');
    expect(keywords).toContain('module');
    expect(keywords).toContain('rescue');
  });

  it('has root/string/heredoc/interpolation states', () => {
    const tokenizer = RUBY_TOKENIZER.tokenizer as Record<string, MonarchRule[]>;
    expect(Object.keys(tokenizer)).toEqual(
      expect.arrayContaining(['root', 'string', 'heredoc', 'interpolation'])
    );
  });

  it('emits ONLY token classes the themes already paint (no new colors)', () => {
    // 'white' is structural — it carries no color anywhere (inherits the editor
    // foreground), exactly like the pre-existing HCL tokenizer's white rule.
    const allowed = new Set([...themeTokenKeys, 'white']);
    const emitted = collectTokenClasses(RUBY_TOKENIZER.tokenizer as Record<string, MonarchRule[]>);
    for (const tokenClass of emitted) {
      expect(allowed.has(tokenClass)).toBe(true);
    }
    // Sanity: the core classes really are emitted.
    expect(Array.from(emitted)).toEqual(
      expect.arrayContaining(['comment', 'string', 'keyword', 'tag'])
    );
  });
});

describe('PUPPET_TOKENIZER', () => {
  it('uses the .puppet token postfix', () => {
    expect(PUPPET_TOKENIZER.tokenPostfix).toBe('.puppet');
  });

  it('declares the Puppet keyword set', () => {
    const keywords = (PUPPET_TOKENIZER.keywords ?? []) as string[];
    expect(keywords).toContain('class');
    expect(keywords).toContain('define');
    expect(keywords).toContain('node');
    expect(keywords).toContain('inherits');
  });

  it('has root/string/interpolation states', () => {
    const tokenizer = PUPPET_TOKENIZER.tokenizer as Record<string, MonarchRule[]>;
    expect(Object.keys(tokenizer)).toEqual(expect.arrayContaining(['root', 'string', 'interpolation']));
  });

  it('emits ONLY token classes the themes already paint (no new colors)', () => {
    const allowed = new Set([...themeTokenKeys, 'white']);
    const emitted = collectTokenClasses(PUPPET_TOKENIZER.tokenizer as Record<string, MonarchRule[]>);
    for (const tokenClass of emitted) {
      expect(allowed.has(tokenClass)).toBe(true);
    }
    expect(Array.from(emitted)).toEqual(
      expect.arrayContaining(['comment', 'string', 'keyword', 'tag'])
    );
  });
});

describe('registerRubyLanguage / registerPuppetLanguage', () => {
  it('registers ruby + puppet once each and stays idempotent', () => {
    registerRubyLanguage();
    registerRubyLanguage(); // second call must be a no-op (idempotency guard)
    registerPuppetLanguage();
    registerPuppetLanguage();

    const ids = monacoStub.languages.map((entry) => entry.id);
    expect(ids.filter((id) => id === 'ruby')).toHaveLength(1);
    expect(ids.filter((id) => id === 'puppet')).toHaveLength(1);
    expect(monacoStub.monarchRegistrations).toContain('ruby');
    expect(monacoStub.monarchRegistrations).toContain('puppet');
  });
});
