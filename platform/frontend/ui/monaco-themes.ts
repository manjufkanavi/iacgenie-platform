// SPDX-License-Identifier: MPL-2.0
import * as monaco from 'monaco-editor';
import { GeneratedFile } from '@/types';

// ============================================================
// HCL Monaco Theme Definitions
// ============================================================

export const iacgenieHclDark: monaco.editor.IStandaloneThemeData = {
  base: 'vs-dark',
  inherit: true,
  rules: [
    { token: 'keyword', foreground: 'a78bfa' },
    { token: 'keyword.directive', foreground: 'a78bfa' },
    { token: 'keyword.control', foreground: '8b5cf6' },
    { token: 'string', foreground: '4ade80' },
    { token: 'string.unquoted', foreground: '60a5fa' },
    { token: 'comment', foreground: '6b728c' },
    { token: 'bracket', foreground: '9ca3af' },
    { token: 'bracket.special', foreground: 'fb923c' },
    { token: 'number', foreground: '22d3ee' },
    { token: 'operator', foreground: 'a8a29e' },
    { token: 'punctuation', foreground: 'a8a29e' },
    { token: 'tag', foreground: 'd97706' },
    { token: 'attribute', foreground: '22d3ee' },
    { token: 'interpolation', foreground: 'ef4444' },
    { token: 'interpolation.bracket', foreground: 'fb923c' },
    { token: 'reference', foreground: 'd97706' },
    { token: 'reference.attribute', foreground: 'd97706' },
  ],
  colors: {
    'editor.background': '#0f172a',
    'editor.foreground': '#e2e8f0',
    'editor.lineHighlightBackground': '#1e293b',
    'editor.selectionBackground': '#334155',
    'editorCursor.foreground': '#94a3b8',
    'editorWhitespace.foreground': '#334155',
    'editorLineNumber.foreground': '#475569',
    'editorIndentGuide.background': '#1e293b',
    'editorBracketMatch.background': '#7c3aed33',
    'editorBracketMatch.border': '#7c3aed',
    'editor.findMatchBackground': '#7c3aed44',
    'editor.findMatchHighlightBackground': '#7c3aed22',
    'editorInlayHint.foreground': '#94a3b8',
    'editorInlayHint.background': '#0f172a',
    'editorLink.activeForeground': '#a78bfa',
    'editorSuggestWidget.background': '#1e293b',
    'editorSuggestWidget.border': '#334155',
    'editorWidget.background': '#1e293b',
    'editorWidget.border': '#334155',
    'scrollbar.shadow': '#0f172a',
    'editorGroupHeader.tabsBackground': '#0f172a',
  },
};

export const iacgenieHclLight: monaco.editor.IStandaloneThemeData = {
  base: 'vs',
  inherit: true,
  rules: [
    { token: 'keyword', foreground: '7c3aed' },
    { token: 'keyword.directive', foreground: '7c3aed' },
    { token: 'keyword.control', foreground: '6d28d9' },
    { token: 'string', foreground: '16a34a' },
    { token: 'string.unquoted', foreground: '2563eb' },
    { token: 'comment', foreground: '6b728c' },
    { token: 'bracket', foreground: '374151' },
    { token: 'bracket.special', foreground: 'ea580c' },
    { token: 'number', foreground: '0891b2' },
    { token: 'operator', foreground: '78716c' },
    { token: 'punctuation', foreground: '78716c' },
    { token: 'tag', foreground: 'b45309' },
    { token: 'attribute', foreground: '0891b2' },
    { token: 'interpolation', foreground: 'dc2626' },
    { token: 'interpolation.bracket', foreground: 'c2410c' },
    { token: 'reference', foreground: 'b45309' },
    { token: 'reference.attribute', foreground: 'd97706' },
  ],
  colors: {
    'editor.background': '#fafafa',
    'editor.foreground': '#1e293b',
    'editor.lineHighlightBackground': '#f1f5f9',
    'editor.selectionBackground': '#fed7aa',
    'editorCursor.foreground': '#64748b',
    'editorWhitespace.foreground': '#e2e8f0',
    'editorLineNumber.foreground': '#94a3b8',
    'editorIndentGuide.background': '#e2e8f0',
    'editorBracketMatch.background': '#7c3aed33',
    'editorBracketMatch.border': '#7c3aed',
    'editor.findMatchBackground': '#7c3aed44',
    'editor.findMatchHighlightBackground': '#7c3aed22',
    'editorInlayHint.foreground': '#64748b',
    'editorInlayHint.background': '#fafafa',
    'editorLink.activeForeground': '#7c3aed',
    'editorSuggestWidget.background': '#ffffff',
    'editorSuggestWidget.border': '#e2e8f0',
    'editorWidget.background': '#ffffff',
    'editorWidget.border': '#e2e8f0',
    'scrollbar.shadow': '#e2e8f0',
    'editorGroupHeader.tabsBackground': '#fafafa',
  },
};

/**
 * P3b (t_09bd9ab0) — standalone LIGHT theme, GitHub Light / Primer tuned.
 * Same rule structure as iacgenieHclDark; the --syn-* palette in
 * styles/theme.css mirrors these values for non-Monaco surfaces. The 'fn'
 * palette slot (#8250df) has no HCL Monarch token; it backs the bracket-match
 * accent below. Kept separate from iacgenieHclLight (legacy m7 palette) so
 * existing consumers keep their current look until they migrate.
 */
export const iacgenieLight: monaco.editor.IStandaloneThemeData = {
  base: 'vs',
  inherit: true,
  rules: [
    { token: 'keyword', foreground: 'cf222e' },
    { token: 'keyword.directive', foreground: 'cf222e' },
    { token: 'keyword.control', foreground: 'cf222e' },
    { token: 'string', foreground: '0a3069' },
    { token: 'string.unquoted', foreground: '0a3069' },
    { token: 'comment', foreground: '6e7781' },
    { token: 'bracket', foreground: '1f2328' },
    { token: 'bracket.special', foreground: '953800' },
    { token: 'number', foreground: '0550ae' },
    { token: 'operator', foreground: 'cf222e' },
    { token: 'punctuation', foreground: '6e7781' },
    { token: 'tag', foreground: '0a3069' },
    { token: 'attribute', foreground: '0550ae' },
    { token: 'interpolation', foreground: 'cf222e' },
    { token: 'interpolation.bracket', foreground: '953800' },
    { token: 'reference', foreground: '953800' },
    { token: 'reference.attribute', foreground: '953800' },
  ],
  colors: {
    'editor.background': '#ffffff',
    'editor.foreground': '#1f2328',
    'editor.lineHighlightBackground': '#f6f8fa',
    'editor.selectionBackground': '#e7f0fb',
    'editorCursor.foreground': '#1f2328',
    'editorWhitespace.foreground': '#d8dee9',
    'editorLineNumber.foreground': '#6e7781',
    'editorIndentGuide.background': '#d8dee9',
    'editorBracketMatch.background': '#f3efff',
    'editorBracketMatch.border': '#8250df',
    'editor.findMatchBackground': '#fdf3d7',
    'editor.findMatchHighlightBackground': '#fdf3d788',
    'editorInlayHint.foreground': '#6e7781',
    'editorInlayHint.background': '#ffffff',
    'editorLink.activeForeground': '#0969da',
    'editorSuggestWidget.background': '#ffffff',
    'editorSuggestWidget.border': '#d8dee9',
    'editorWidget.background': '#ffffff',
    'editorWidget.border': '#d8dee9',
    'scrollbar.shadow': '#d8dee9',
    'editorGroupHeader.tabsBackground': '#ffffff',
  },
};

// ============================================================
// HCL Monarch Tokenizer
// ============================================================

export function registerHCLLanguage(): void {
  if (monaco.languages.getLanguages().find((l) => l.id === 'hcl')) {
    return;
  }

  monaco.languages.register({ id: 'hcl' });

  monaco.languages.setMonarchTokensProvider('hcl', {
    tokenPostfix: '.hcl',

    // Top-level regex patterns (used as defaults before tokenizer states)
    keywords: [
      'resource',
      'data',
      'output',
      'variable',
      'module',
      'provider',
      'terraform',
      'locals',
      'dynamic',
      'null',
      'true',
      'false',
      'if',
      'for_each',
      'else',
      'in',
    ],

    typekeywords: [
      'for',
    ],

    // Symbols used as operators
    operators: [
      '=',
      '==',
      '!=',
      '<',
      '>',
      '<=',
      '>=',
      '+',
      '-',
      '*',
      '/',
      '%',
      '&',
      '|',
      '^',
      '!',
      '~',
      '?',
      '&&',
      '||',
    ],

    // Numbers
    number: /\d+(\.\d+)?/,

    // Delimiters
    delimiters: /[{}[\]()]/,

    // Symbols for escaping
    escapes: /\\./,

    // The default token type: 'token'
    // The tokenizer can be referenced by name: stateName: [...]
    tokenizer: {
      root: [
        // Comments
        [/\/\/.*$/, 'comment'],

        // Heredoc
        [/<<\s*'?(\w+)\'?/, { token: 'tag', bracket: '@open', next: 'heredoc.$1' }],

        // Double-quote strings with escape sequences
        [/\"/, { token: 'string', bracket: '@open', next: 'string' }],

        // Interpolation
        [/=\s*/, { token: 'operator', bracket: '@open' }],
        [/\$\{/, { token: 'interpolation.bracket', bracket: '@open', next: 'interpolation' }],

        // Block labels
        [/'[^']*'/, 'string'],
        [/"[^"]*"/, 'string'],

        // Keywords
        [/\b(resource|data|output|variable|module|provider|terraform)\b/, 'keyword'],
        [/\b(locals|dynamic|for_each|else|in|if|null|true|false)\b/, 'keyword.control'],
        [/\b(for)\b/, 'typekeyword'],

        // Numbers
        [/\d+(\.\d+)?/, 'number'],

        // References (resource_type.name.attr pattern)
        [/[a-zA-Z_][a-zA-Z0-9_]*\.[a-zA-Z_][a-zA-Z0-9_]*\.[a-zA-Z_][a-zA-Z0-9_]*/, 'reference'],
        [/[a-zA-Z_][a-zA-Z0-9_]*\.[a-zA-Z_][a-zA-Z0-9_]*/, { token: 'reference.attribute', next: '@pop' }],

        // Directives
        [/^\s*#\s*.*/, 'keyword.directive'],

        // Operators
        [/[+*/%=&|^~!?<>=-]+/, 'operator'],

        // Brackets
        [/[{}[\](),]/, 'bracket'],

        // Punctuation
        [/[;,]/, 'punctuation'],

        // Whitespace
        [/ +/, 'white'],

        // Unquoted block labels (before = or on their own)
        [/^[a-zA-Z_][a-zA-Z0-9_]*==/, 'attribute'],
      ],

      string: [
        [/[^"\\]+/, 'string'],
        [/\\./, 'escape'],
        [/"/, { token: 'string', bracket: '@close', next: '@pop' }],
      ],

      interpolation: [
        [/\}/, { token: 'interpolation.bracket', bracket: '@close', next: '@pop' }],
        [/\$\{/, { token: 'interpolation.bracket', bracket: '@open' }],
        [/[^}]+/, 'interpolation'],
      ],

      heredoc: [
        [/./, 'string'],
      ],
    },
  });
}

// ============================================================
// Ruby Monarch Tokenizer (T6 — Chef manifests)
// ============================================================

/**
 * PURE tokenizer DATA (no side effects, no Monaco bootstrapping) so unit tests
 * can assert its shape without loading the editor bundle. Emits ONLY token
 * classes that already exist in the iacgenie themes above — never new colors.
 * 'white' is structural (inherits the editor foreground), same precedent as
 * the HCL tokenizer.
 */
export const RUBY_TOKENIZER: monaco.languages.IMonarchLanguage = {
  tokenPostfix: '.ruby',

  defaultToken: '',

  keywords: [
    'def',
    'class',
    'module',
    'if',
    'elsif',
    'else',
    'unless',
    'end',
    'do',
    'begin',
    'rescue',
    'ensure',
    'then',
    'when',
    'case',
    'return',
    'yield',
    'break',
    'next',
    'redo',
    'retry',
  ],

  operators: ['=>', '->', '===', '!~'],

  tokenizer: {
    root: [
      // Comments
      [/#.*$/, 'comment'],

      // Heredocs (<<EOS, <<-EOS, <<~EOS, optionally quoted tag) — mirrors the
      // HCL heredoc pattern; the dynamic state falls back to `heredoc`.
      [/<<[~-]?['"]?(\w+)['"]?/, { token: 'tag', bracket: '@open', next: 'heredoc.$1' }],

      // Double-quoted strings (enter the string state for #{...} interpolation)
      [/"(?=.)/, { token: 'string', bracket: '@open', next: 'string' }],

      // Single-quoted strings
      [/'(?:[^'\\]|\\.)*'/, 'string'],

      // Symbols (:name, :name?, :name!, :name=)
      [/:[a-zA-Z_]\w*[?!=]?/, 'attribute'],

      // Instance / class / global variables (@x, @@x, $x)
      [/[@$]{1,2}[a-zA-Z_]\w*/, 'reference'],

      // Constants (Chef resource names, module paths)
      [/\b[A-Z]\w*\b/, 'tag'],

      // Keywords
      [/\b(def|class|module|if|elsif|else|unless|end|do|begin|rescue|ensure|then|when|case|return|yield|break|next|redo|retry)\b/, 'keyword'],
      [/\b(true|false|nil|self|super|and|or|not)\b/, 'keyword.control'],

      // Numbers
      [/\d+(\.\d+)?/, 'number'],

      // Operators (covers => -> === !~ and single-char arithmetic/logic)
      [/[+*/%<>=&|^~?!:-]+/, 'operator'],

      // Brackets
      [/[{}[\]()]/, 'bracket'],

      // Punctuation
      [/[,;]/, 'punctuation'],

      // Whitespace
      [/ +/, 'white'],
    ],

    string: [
      // Interpolation inside double quotes: #{ expr }
      [/#\{/, { token: 'interpolation.bracket', bracket: '@open', next: 'interpolation' }],
      [/[^"\\#]+/, 'string'],
      // A bare '#' inside a string is content, not a comment opener.
      [/#[^{\n]/, 'string'],
      // Escape sequences stay 'string' (no new token classes).
      [/\\./, 'string'],
      [/"$/, { token: 'string', bracket: '@close', next: '@pop' }],
      [/"(?=.)/, { token: 'string', bracket: '@open', next: 'string' }],
    ],

    interpolation: [
      [/\}/, { token: 'interpolation.bracket', bracket: '@close', next: '@pop' }],
      [/#\{/, { token: 'interpolation.bracket', bracket: '@open' }],
      [/[^}]+/, 'interpolation'],
    ],

    heredoc: [
      [/./, 'string'],
    ],
  },
};

export function registerRubyLanguage(): void {
  if (monaco.languages.getLanguages().find((l) => l.id === 'ruby')) {
    return;
  }

  monaco.languages.register({ id: 'ruby' });
  monaco.languages.setMonarchTokensProvider('ruby', RUBY_TOKENIZER);
}

// ============================================================
// Puppet Monarch Tokenizer (T6 — Puppet manifests)
// ============================================================

/**
 * PURE tokenizer DATA — same purity/color rules as {@link RUBY_TOKENIZER}.
 */
export const PUPPET_TOKENIZER: monaco.languages.IMonarchLanguage = {
  tokenPostfix: '.puppet',

  defaultToken: '',

  keywords: [
    'class',
    'define',
    'node',
    'site',
    'inherits',
    'contains',
    'include',
    'require',
  ],

  operators: ['=>', '->', '~>'],

  tokenizer: {
    root: [
      // Comments
      [/#.*$/, 'comment'],

      // Variables ($name, $fqdn::var)
      [/\$[a-zA-Z0-9_:]+/, 'reference'],

      // Resource type names — bare words and capitalized types/classes
      [/\b(package|file|service|exec|user|group|cron|mount|schedule|notify|host|stage|vcsrepo|sshkey|telnet|yang|zone)\b/, 'tag'],
      [/\b[A-Z]\w*\b/, 'tag'],

      // Attribute names (identifier directly before =>)
      [/[a-zA-Z_]\w*(?=\s*=>)/, 'attribute'],

      // Double-quoted strings with ${...} interpolation
      [/"(?=.)/, { token: 'string', bracket: '@open', next: 'string' }],

      // Single-quoted strings
      [/'(?:[^'\\]|\\.)*'/, 'string'],

      // Keywords
      [/\b(class|define|node|site|inherits|contains|include|require)\b/, 'keyword'],
      [/\b(true|false|undef|if|elsif|else|case|default|and|or|not)\b/, 'keyword.control'],

      // Numbers
      [/\d+(\.\d+)?/, 'number'],

      // Arrows and assignment operators
      [/=>|->|~>|\+|-|=|<|>|\*|\/|%/, 'operator'],

      // Brackets
      [/[{}[\]()]/, 'bracket'],

      // Punctuation (':'' doubles as the case-selector separator)
      [/[,;:]/, 'punctuation'],

      // Whitespace
      [/ +/, 'white'],
    ],

    string: [
      // Interpolation inside double quotes: ${ expr }
      [/\$\{/, { token: 'interpolation.bracket', bracket: '@open', next: 'interpolation' }],
      [/\$[a-zA-Z0-9_:]+/, 'string'],
      [/[^"\\$]+/, 'string'],
      // A bare '$' inside a string is content, not a variable opener.
      [/\$[^{\n]/, 'string'],
      [/\\./, 'string'],
      [/"$/, { token: 'string', bracket: '@close', next: '@pop' }],
      [/"(?=.)/, { token: 'string', bracket: '@open', next: 'string' }],
    ],

    interpolation: [
      [/\}/, { token: 'interpolation.bracket', bracket: '@close', next: '@pop' }],
      [/\$\{/, { token: 'interpolation.bracket', bracket: '@open' }],
      [/[^}]+/, 'interpolation'],
    ],
  },
};

export function registerPuppetLanguage(): void {
  if (monaco.languages.getLanguages().find((l) => l.id === 'puppet')) {
    return;
  }

  monaco.languages.register({ id: 'puppet' });
  monaco.languages.setMonarchTokensProvider('puppet', PUPPET_TOKENIZER);
}

// ============================================================
// Language Detection
// ============================================================

export function getLanguageFromExtension(file: GeneratedFile): string {
  const ext = file.name.split('.').pop()?.toLowerCase() ?? '';
  // T6: .rb (Chef) and .pp (Puppet) get their own Monarch tokenizers above —
  // before T6 they fell through to the 'hcl' default and CM manifests were
  // highlighted as Terraform. YAML ansible-awareness is a deliberate no-op:
  // Monaco's built-in yaml tokenizer already handles '#' comments and ansible
  // playbooks are valid YAML; a custom yaml tokenizer is risk > reward.
  // (.erb/.epp remain out of scope.)
  const langMap: Record<string, string> = {
    tf: 'hcl',
    tfvars: 'hcl',
    rb: 'ruby',
    pp: 'puppet',
    json: 'json',
    sh: 'shell',
    bash: 'shell',
    yaml: 'yaml',
    yml: 'yaml',
    to: 'hcl',
    tom: 'hcl',
    tfstate: 'json',
    md: 'markdown',
    txt: 'plaintext',
    py: 'python',
    js: 'javascript',
    ts: 'typescript',
    go: 'go',
  };
  return langMap[ext] ?? 'plaintext';
}

// ============================================================
// T2 — Project-aware language resolution (Chef / Ansible)
// ============================================================

/**
 * T2: resolve the Monaco language id for a generated file, taking the project's
 * elected configuration-management tool into account.
 *
 * - `.rb`: Chef manifests get the dedicated chef tokenizer when the project
 *   elected Chef; otherwise plain Ruby.
 * - `.yml`/`.yaml`: ansible playbooks are detected by content sniffing
 *   (hosts:/tasks:/- name:/- hosts:) OR by an ansible-elected project;
 *   anything else stays plain yaml.
 * - everything else: the static extension map ({@link getLanguageFromExtension}).
 */
export function resolveLanguage(file: GeneratedFile, projectTool: string | null | undefined): string {
  const ext = file.name.split('.').pop()?.toLowerCase() ?? '';
  if (ext === 'rb') {
    return projectTool === 'chef' ? 'chef' : 'ruby';
  }
  if (ext === 'yml' || ext === 'yaml') {
    const content = file.content ?? '';
    const looksLikePlaybook = /(^|\n)\s*(hosts:|tasks:|- name:|- hosts:)/.test(content);
    if (looksLikePlaybook || projectTool === 'ansible') {
      return 'ansible';
    }
    return 'yaml';
  }
  return getLanguageFromExtension(file);
}

/**
 * T2: Chef Monarch tokenizer — the Ruby tokenizer plus resource-keyword tag
 * rules and node references PREPENDED to root (so they win over the Ruby
 * capitalized-word and instance-variable rules). RUBY_TOKENIZER itself is
 * never mutated — its object identity/shape is pinned by unit tests.
 * Emits ONLY token classes the themes already paint.
 */
export const CHEF_TOKENIZER: monaco.languages.IMonarchLanguage = {
  ...RUBY_TOKENIZER,
  tokenPostfix: '.chef',
  tokenizer: {
    ...RUBY_TOKENIZER.tokenizer,
    root: [
      // Chef resource keywords (service/package/file/…) — must precede the
      // capitalized-word rule below.
      [/\b(service|package|file|directory|template|remote_file|execute|user|group|cron|cookbook_file|web_app|apt|yum|dpkg_package|mount|sysctl|hostname|timezone|file_line|alternatives|iis_pool|powershell_script|batch)\b(?=\s+)/, 'tag'],
      // Node objects: node['role[web]'] and node.normal_attr chains.
      [/\bnode\[[^\]]*\]/, 'reference'],
      [/\bnode\.[a-zA-Z_]\w*/, 'reference'],
      ...(RUBY_TOKENIZER.tokenizer!.root),
    ],
  },
};

export function registerChefLanguage(): void {
  if (monaco.languages.getLanguages().find((l) => l.id === 'chef')) {
    return;
  }

  monaco.languages.register({ id: 'chef' });
  monaco.languages.setMonarchTokensProvider('chef', CHEF_TOKENIZER);
}

/**
 * T2: Ansible Monarch tokenizer — YAML skeleton + Jinja2 interpolation states.
 * PURE data (no side effects). Emits ONLY token classes the themes already
 * paint ('comment'/'string'/'attribute'/'tag'/'keyword'/'keyword.control'/
 * 'reference'/'number'/'bracket'/'punctuation'/'operator'/'white'/
 * 'interpolation'/'interpolation.bracket'); unknown constructs fall through
 * to defaultToken ''.
 */
export const ANSIBLE_TOKENIZER: monaco.languages.IMonarchLanguage = {
  tokenPostfix: '.ansible',

  defaultToken: '',

  tokenizer: {
    root: [
      // Comments
      [/#.*$/, 'comment'],

      // Jinja2 openers — {{ expr }} and {% statement %} enter the jinja state.
      [/\{\{/, { token: 'interpolation.bracket', bracket: '@open', next: 'jinja' }],
      [/\{%/, { token: 'keyword.control', bracket: '@open', next: 'jinja' }],

      // Quoted strings
      [/"(?:[^"\\]|\\.)*"/, 'string'],
      [/'(?:[^'\\]|\\.)*'/, 'string'],

      // Numbers
      [/\b\d+(\.\d+)?\b/, 'number'],

      // Boolean / null scalars
      [/\b(true|false|null|yes|no)\b/, 'keyword.control'],

      // YAML mapping keys (identifier followed by ':')
      [/[a-zA-Z_][\w.-]*(?=\s*:)/, 'attribute'],

      // Ansible module names (fully-qualified or bare)
      [/\b(ansible\.builtin\.[a-z_]+|copy|template|file|service|package|debug|set_fact|assert|command|shell|include_tasks|import_tasks|meta|block|rescue|always)\b/, 'tag'],

      // List-dash markers at line start
      [/^\s*- /, 'operator'],

      // Bare variables ($fact) — reuse the reference class
      [/\$[a-zA-Z_][\w]*/, 'reference'],

      // Brackets / punctuation
      [/[{}[\]()]/, 'bracket'],
      [/[,;]/, 'punctuation'],

      // Whitespace
      [/\s+/, 'white'],
    ],

    jinja: [
      // Closers pop back to root.
      [/\}\}|%\}/, { token: 'interpolation.bracket', bracket: '@close', next: '@pop' }],
      // Nested Jinja openers reopen a nested jinja context.
      [/\{\{/, { token: 'interpolation.bracket', bracket: '@open', next: 'jinja' }],
      [/\{%/, { token: 'keyword.control', bracket: '@open', next: 'jinja' }],
      // Jinja expression content.
      [/[^{}%]+/, 'interpolation'],
      // Stray braces inside jinja stay interpolation-colored.
      [/[{}%]/, 'interpolation'],
    ],
  },
};

export function registerAnsibleLanguage(): void {
  if (monaco.languages.getLanguages().find((l) => l.id === 'ansible')) {
    return;
  }

  monaco.languages.register({ id: 'ansible' });
  monaco.languages.setMonarchTokensProvider('ansible', ANSIBLE_TOKENIZER);
}

/** Languages offered by the StatusBar chip override popover (T2). */
export const LANGUAGES_FOR_OVERRIDE = ['hcl','ruby','chef','puppet','ansible','yaml','json','shell','markdown','plaintext'] as const;
