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
  ANSIBLE_TOKENIZER,
  CHEF_TOKENIZER,
  LANGUAGES_FOR_OVERRIDE,
  PUPPET_TOKENIZER,
  RUBY_TOKENIZER,
  getLanguageFromExtension,
  iacgenieHclDark,
  registerAnsibleLanguage,
  registerChefLanguage,
  registerPuppetLanguage,
  registerRubyLanguage,
  resolveLanguage,
} from '../ui/monaco-themes';
import type { GeneratedFile } from '../types';

const file = (name: string): GeneratedFile => ({ name, language: '', content: '' });
// T2: content-aware factory (the plain `file()` helper hardcodes content: '').
const fileWithContent = (name: string, content: string): GeneratedFile => ({ name, language: '', content });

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

  it('falls back to plaintext for unknown or blank names', () => {
    // T2: the fallback changed from 'hcl' to 'plaintext' — Terraform-hijacking
    // unknown extensions made every non-IaC file look like HCL.
    expect(getLanguageFromExtension(file('mystery.xyz'))).toBe('plaintext');
    expect(getLanguageFromExtension(file('noextension'))).toBe('plaintext');
    expect(getLanguageFromExtension(file(''))).toBe('plaintext');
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

// ---------------------------------------------------------------------------
// T2 — resolveLanguage (project-aware)
// ---------------------------------------------------------------------------

describe('resolveLanguage — T2 project-aware resolution', () => {
  it('maps .rb to chef only when the project elected chef', () => {
    expect(resolveLanguage(file('recipes/default.rb'), 'chef')).toBe('chef');
    expect(resolveLanguage(file('recipes/default.rb'), 'ansible')).toBe('ruby');
    expect(resolveLanguage(file('recipes/default.rb'), null)).toBe('ruby');
    expect(resolveLanguage(file('recipes/default.rb'), undefined)).toBe('ruby');
  });

  it('sniffs ansible playbooks by content', () => {
    const playbook = fileWithContent('site.yml', '- hosts: web\n  tasks:\n    - name: install\n');
    expect(resolveLanguage(playbook, null)).toBe('ansible');
  });

  it('treats any yml/yaml as ansible when the project elected ansible', () => {
    expect(resolveLanguage(fileWithContent('vars.yml', 'a: 1'), 'ansible')).toBe('ansible');
  });

  it('keeps plain yaml files as yaml', () => {
    expect(resolveLanguage(fileWithContent('vars.yml', 'a: 1'), null)).toBe('yaml');
    expect(resolveLanguage(fileWithContent('config.yaml', 'x: [1, 2]'), 'chef')).toBe('yaml');
  });

  it('delegates other extensions to the extension map regardless of projectTool', () => {
    expect(resolveLanguage(file('main.tf'), 'chef')).toBe('hcl');
    expect(resolveLanguage(file('site.pp'), 'puppet')).toBe('puppet');
    expect(resolveLanguage(file('mystery.xyz'), 'ansible')).toBe('plaintext');
  });
});

// ---------------------------------------------------------------------------
// T2 — CHEF_TOKENIZER
// ---------------------------------------------------------------------------

describe('CHEF_TOKENIZER', () => {
  it('uses the .chef token postfix', () => {
    expect(CHEF_TOKENIZER.tokenPostfix).toBe('.chef');
  });

  it('does not mutate RUBY_TOKENIZER', () => {
    expect(RUBY_TOKENIZER.tokenPostfix).toBe('.ruby');
  });

  it('prepends resource-keyword + node-reference rules to root', () => {
    const root = (CHEF_TOKENIZER.tokenizer as Record<string, MonarchRule[]>).root;
    // JSON.stringify drops RegExp bodies ('{}') — scan the pattern sources.
    const sources = root
      .map((rule) => (rule[0] instanceof RegExp ? (rule[0] as RegExp).source : ''))
      .join('|');
    expect(sources).toContain('service');
    expect(sources).toContain('package');
    expect(sources).toContain('node');
  });

  it('emits ONLY token classes the themes already paint (no new colors)', () => {
    const allowed = new Set([...themeTokenKeys, 'white']);
    const emitted = collectTokenClasses(CHEF_TOKENIZER.tokenizer as Record<string, MonarchRule[]>);
    for (const tokenClass of emitted) {
      expect(allowed.has(tokenClass)).toBe(true);
    }
  });
});

// ---------------------------------------------------------------------------
// T2 — ANSIBLE_TOKENIZER
// ---------------------------------------------------------------------------

describe('ANSIBLE_TOKENIZER', () => {
  it('uses the .ansible token postfix and an empty defaultToken', () => {
    expect(ANSIBLE_TOKENIZER.tokenPostfix).toBe('.ansible');
    expect(ANSIBLE_TOKENIZER.defaultToken).toBe('');
  });

  it('has a jinja state alongside root', () => {
    const tokenizer = ANSIBLE_TOKENIZER.tokenizer as Record<string, MonarchRule[]>;
    expect(Object.keys(tokenizer)).toEqual(expect.arrayContaining(['root', 'jinja']));
  });

  it('emits ONLY token classes the themes already paint (no new colors)', () => {
    const allowed = new Set([...themeTokenKeys, 'white']);
    const emitted = collectTokenClasses(ANSIBLE_TOKENIZER.tokenizer as Record<string, MonarchRule[]>);
    for (const tokenClass of emitted) {
      expect(allowed.has(tokenClass)).toBe(true);
    }
    expect(Array.from(emitted)).toEqual(
      expect.arrayContaining(['comment', 'string', 'attribute', 'tag', 'interpolation', 'interpolation.bracket'])
    );
  });
});

// ---------------------------------------------------------------------------
// T2 — LANGUAGES_FOR_OVERRIDE + registration idempotency
// ---------------------------------------------------------------------------

describe('LANGUAGES_FOR_OVERRIDE / registerChefLanguage / registerAnsibleLanguage', () => {
  it('offers a stable override list including both CM languages', () => {
    expect(LANGUAGES_FOR_OVERRIDE).toContain('chef');
    expect(LANGUAGES_FOR_OVERRIDE).toContain('ansible');
    expect(LANGUAGES_FOR_OVERRIDE).toContain('plaintext');
  });

  it('registers chef + ansible once each and stays idempotent', () => {
    // NOTE: monacoStub state accumulates across this file — assert on counts,
    // never absolute positions.
    registerChefLanguage();
    registerChefLanguage(); // second call must be a no-op (idempotency guard)
    registerAnsibleLanguage();
    registerAnsibleLanguage();

    const ids = monacoStub.languages.map((entry) => entry.id);
    expect(ids.filter((id) => id === 'chef')).toHaveLength(1);
    expect(ids.filter((id) => id === 'ansible')).toHaveLength(1);
    expect(monacoStub.monarchRegistrations).toContain('chef');
    expect(monacoStub.monarchRegistrations).toContain('ansible');
  });
});
