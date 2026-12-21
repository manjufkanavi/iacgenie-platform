// SPDX-License-Identifier: MPL-2.0
import { describe, expect, it } from 'vitest';
import {
  MARKER_OWNER,
  MISSING_MESSAGE_PLACEHOLDER,
  ansibleLintAdapter,
  ansibleSyntaxAdapter,
  chefCookstyleAdapter,
  chefSyntaxAdapter,
  diagnosticsToFileMarkers,
  markerEligibleProblems,
  monacoSeverity,
  opentofuAdapter,
  pickMarkerKey,
  puppetLintAdapter,
  puppetParserAdapter,
  securityFindingsToProblems,
  securitySourceChip,
  shouldDropStaleMarkers,
  toProblemSeverity,
  toSecuritySeverity,
  toolDiagnosticsToProblems,
} from '../ui/diagnosticsMarkers';
import type { NormalizedProblem, SecurityFinding, ToolDiagnostic } from '../ui/diagnosticsMarkers';

const problem = (overrides: Partial<NormalizedProblem>): NormalizedProblem => ({
  id: 'prob-0',
  severity: 'error',
  message: 'Unexpected token',
  ...overrides,
});

describe('diagnosticsMarkers', () => {
  it('maps the server severity vocabulary onto the three UI levels', () => {
    expect(MARKER_OWNER).toBe('iacgenie-diagnostics');
    expect(toProblemSeverity('error')).toBe('error');
    expect(toProblemSeverity('warning')).toBe('warning');
    expect(toProblemSeverity('warn')).toBe('warning');
    expect(toProblemSeverity('info')).toBe('info');
    expect(toProblemSeverity('notice')).toBe('info');
    expect(toProblemSeverity('hint')).toBe('info');
    expect(toProblemSeverity('fatal')).toBe('warning'); // unknown degrades, never guessed high
    expect(toProblemSeverity(undefined)).toBe('warning');
    expect(toProblemSeverity(null)).toBe('warning');
    expect(toProblemSeverity('')).toBe('warning');
  });

  it('exposes the numeric monaco.MarkerSeverity values', () => {
    expect(monacoSeverity('error')).toBe(8);
    expect(monacoSeverity('warning')).toBe(4);
    expect(monacoSeverity('info')).toBe(2);
  });

  it('groups markers per file and sorts them by line then column', () => {
    const grouped = diagnosticsToFileMarkers([
      problem({ id: 'a', message: 'third', file: 'main.tf', line: 9, column: 3 }),
      problem({ id: 'b', message: 'first', file: 'main.tf', line: 2, column: 7 }),
      problem({ id: 'c', message: 'other file', file: 'vars.tf', line: 1, column: 1 }),
      problem({ id: 'd', message: 'second', file: 'main.tf', line: 2, column: 1 }),
    ]);

    expect(Array.from(grouped.keys()).sort()).toEqual(['main.tf', 'vars.tf']);
    const main = grouped.get('main.tf') || [];
    expect(main.map((marker) => marker.message)).toEqual(['second', 'first', 'third']);
    expect(main[0]).toMatchObject({
      severity: 8,
      startLineNumber: 2,
      startColumn: 1,
      endLineNumber: 2,
      endColumn: 2,
    });
  });

  it('clamps unusable positions to the first cell of the document', () => {
    const grouped = diagnosticsToFileMarkers([
      problem({ id: 'z1', message: 'below the first line', file: 'main.tf', line: 0, column: 0 }),
      problem({ id: 'z2', message: 'negative coordinates', file: 'main.tf', line: -4, column: -2 }),
      problem({ id: 'z3', message: 'fractional coordinates', file: 'main.tf', line: 3.9, column: 7.2 }),
      problem({ id: 'z4', message: 'missing coordinates', file: 'main.tf', line: Number.NaN, column: undefined }),
    ]);
    const markers = grouped.get('main.tf') || [];
    expect(markers).toHaveLength(4);
    // Three unusable positions collapse onto 1:1 and sort ahead of the real one.
    expect(markers[0]).toMatchObject({ startLineNumber: 1, startColumn: 1 });
    expect(markers[1]).toMatchObject({ startLineNumber: 1, startColumn: 1 });
    expect(markers[2]).toMatchObject({ startLineNumber: 1, startColumn: 1 });
    expect(markers[3]).toMatchObject({ startLineNumber: 3, startColumn: 7 });
  });

  it('dedupes identical file/line/column/message triples', () => {
    const grouped = diagnosticsToFileMarkers([
      problem({ id: 'dup-1', file: 'main.tf', line: 4, column: 2, message: 'same' }),
      problem({ id: 'dup-2', file: 'main.tf', line: 4, column: 2, message: 'same' }),
      problem({ id: 'dup-3', file: 'main.tf', line: 4, column: 3, message: 'same' }),
      problem({ id: 'dup-4', file: 'main.tf', line: 4, column: 2, message: 'different' }),
    ]);
    const markers = grouped.get('main.tf') || [];
    expect(markers).toHaveLength(3);
    // Sorted by line then column: the two line-4 markers precede the line-4/col-3 twin.
    expect(markers.map((marker) => marker.startColumn)).toEqual([2, 2, 3]);
    expect(markers.map((marker) => marker.message)).toEqual(['same', 'different', 'same']);
  });

  it('never leaks snippets into the marker message', () => {
    const grouped = diagnosticsToFileMarkers([
      problem({
        id: 'snip',
        file: 'main.tf',
        line: 5,
        column: 1,
        message: 'Reference to undeclared input variable',
        snippet: '  value = var.nope',
      }),
    ]);
    const markers = grouped.get('main.tf') || [];
    expect(markers).toHaveLength(1);
    expect(markers[0].message).toBe('Reference to undeclared input variable');
    expect(JSON.stringify(markers)).not.toContain('var.nope');
  });

  it('skips problems without a usable file and returns an empty map for empty input', () => {
    expect(diagnosticsToFileMarkers([])).toEqual(new Map());
    const grouped = diagnosticsToFileMarkers([
      problem({ id: 'nofile', file: null }),
      problem({ id: 'blank', file: '   ' }),
      problem({ id: 'missing' }),
    ]);
    expect(grouped.size).toBe(0);
  });

  describe('pickMarkerKey', () => {
    const byFile = diagnosticsToFileMarkers([
      problem({ id: 'k1', file: 'modules/net/main.tf', line: 1, column: 1 }),
      problem({ id: 'k2', file: 'outputs.tf', line: 1, column: 1 }),
    ]);

    it('prefers an exact match', () => {
      expect(pickMarkerKey(byFile, 'modules/net/main.tf')).toBe('modules/net/main.tf');
    });

    it('falls back to a unique basename match', () => {
      const flat = diagnosticsToFileMarkers([
        problem({ id: 'f1', file: 'nested/deep/main.tf', line: 1, column: 1 }),
      ]);
      expect(pickMarkerKey(flat, 'main.tf')).toBe('nested/deep/main.tf');
    });

    it('returns null when basenames are ambiguous', () => {
      const ambiguous = diagnosticsToFileMarkers([
        problem({ id: 'amb-1', file: 'a/main.tf', line: 1, column: 1 }),
        problem({ id: 'amb-2', file: 'b/main.tf', line: 1, column: 1 }),
      ]);
      expect(pickMarkerKey(ambiguous, 'main.tf')).toBeNull();
    });

    it('returns null when nothing matches or no file is open', () => {
      expect(pickMarkerKey(byFile, 'nowhere.tf')).toBeNull();
      expect(pickMarkerKey(byFile, null)).toBeNull();
      expect(pickMarkerKey(byFile, undefined)).toBeNull();
      expect(pickMarkerKey(new Map(), 'main.tf')).toBeNull();
    });
  });
});

// ---------------------------------------------------------------------------
// P2b — Security findings mapping (ADDITIVE suite; nothing above is touched)
// ---------------------------------------------------------------------------

const finding = (overrides: Partial<SecurityFinding>): SecurityFinding => ({
  scanner: 'checkov',
  check_id: 'CKV_AWS_20',
  severity: 'HIGH',
  file: 'main.tf',
  line: 12,
  message: 'S3 bucket does not have server-side encryption configured',
  ...overrides,
});

describe('toSecuritySeverity', () => {
  it('maps the backend vocabulary case-insensitively', () => {
    expect(toSecuritySeverity('CRITICAL')).toBe('error');
    expect(toSecuritySeverity('HIGH')).toBe('error');
    expect(toSecuritySeverity('critical')).toBe('error');
    expect(toSecuritySeverity('High')).toBe('error');
    expect(toSecuritySeverity('MEDIUM')).toBe('warning');
    expect(toSecuritySeverity('LOW')).toBe('info');
  });

  it('degrades unknown severities to the middle ground', () => {
    expect(toSecuritySeverity('UNKNOWN')).toBe('warning');
    expect(toSecuritySeverity('')).toBe('warning');
    expect(toSecuritySeverity(null)).toBe('warning');
    expect(toSecuritySeverity(undefined)).toBe('warning');
    expect(toSecuritySeverity('banana')).toBe('warning');
  });
});

describe('securitySourceChip', () => {
  it('joins scanner and check_id with a middot chip', () => {
    expect(securitySourceChip(finding({}))).toBe('checkov · CKV_AWS_20');
  });

  it('falls back to whichever part exists, then to plain security', () => {
    expect(securitySourceChip(finding({ check_id: '' }))).toBe('checkov');
    expect(securitySourceChip(finding({ scanner: '  ' }))).toBe('CKV_AWS_20');
    expect(securitySourceChip(finding({ scanner: '', check_id: null as unknown as string }))).toBe('security');
  });
});

describe('securityFindingsToProblems', () => {
  it('maps findings with unique ids, preserved lines and source chips', () => {
    const problems = securityFindingsToProblems([
      finding({}),
      finding({ check_id: 'CKV_AWS_88', severity: 'LOW', line: 3 }),
    ]);
    expect(problems.map((p) => p.id)).toEqual(['sec-0', 'sec-1']);
    expect(problems[0].severity).toBe('error');
    expect(problems[0].line).toBe(12); // PRESERVED, never collapsed
    expect(problems[0].column).toBeNull();
    expect(problems[0].source).toBe('checkov · CKV_AWS_20');
    expect(problems[0].fileScope).toBeFalsy();
    expect(problems[1].severity).toBe('info');
  });

  it('marks line-less findings as file-scope but still lists them', () => {
    const fileless = securityFindingsToProblems([finding({ file: null, line: null })]);
    expect(fileless).toHaveLength(1);
    expect(fileless[0].fileScope).toBe(true);
    expect(fileless[0].file).toBeNull();
    expect(fileless[0].line).toBeNull();
  });

  it('skips malformed entries and coerces odd field types', () => {
    const problems = securityFindingsToProblems([
      null as unknown as SecurityFinding,
      'not-an-object' as unknown as SecurityFinding,
      finding({ message: 42 as unknown as string, line: Number.NaN, file: '   ' }),
    ]);
    expect(problems).toHaveLength(1);
    expect(problems[0].message).toBe('');
    expect(problems[0].file).toBeNull();
    expect(problems[0].line).toBeNull();
    expect(problems[0].fileScope).toBe(true);
    expect(securityFindingsToProblems(null as unknown as SecurityFinding[])).toEqual([]);
  });
});

describe('markerEligibleProblems', () => {
  it('drops only file-scope problems', () => {
    const list = [
      problem({ id: 'a' }),
      problem({ id: 'b', fileScope: true }),
      problem({ id: 'c', fileScope: false }),
    ];
    expect(markerEligibleProblems(list).map((p) => p.id)).toEqual(['a', 'c']);
  });

  it('returns an empty list for non-array input', () => {
    expect(markerEligibleProblems(null as unknown as NormalizedProblem[])).toEqual([]);
    expect(markerEligibleProblems(undefined as unknown as NormalizedProblem[])).toEqual([]);
  });

  it('regression guard: validate-path output is untouched by fileScope absence', () => {
    // A classic validate problem flows through unchanged end to end.
    const grouped = diagnosticsToFileMarkers(
      markerEligibleProblems([problem({ id: 'v', file: 'main.tf', line: 2, column: 11 })])
    );
    const markers = grouped.get('main.tf') || [];
    expect(markers).toHaveLength(1);
    expect(markers[0]).toMatchObject({ severity: 8, startLineNumber: 2, startColumn: 11 });
  });
});

describe('shouldDropStaleMarkers (T6)', () => {
  it('keeps batches whose origin matches the current model version', () => {
    expect(shouldDropStaleMarkers(5, 5)).toBe(false);
  });

  it('drops batches computed against a superseded model version', () => {
    expect(shouldDropStaleMarkers(6, 5)).toBe(true);
    expect(shouldDropStaleMarkers(5, 6)).toBe(true);
  });

  it('never treats the synchronous path (undefined/null origin) as stale', () => {
    expect(shouldDropStaleMarkers(3, undefined)).toBe(false);
    expect(shouldDropStaleMarkers(3, null)).toBe(false);
  });

  it('degrades sanely on non-number inputs', () => {
    // A non-number origin is ignored — treated as "no origin recorded".
    expect(shouldDropStaleMarkers(3, 'x' as unknown as number)).toBe(false);
    // A nonsensical current version conservatively drops async batches rather
    // than squiggling positions we cannot verify.
    expect(shouldDropStaleMarkers(Number.NaN, 2)).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// T3 — adapter registry + generalized mapper
// ---------------------------------------------------------------------------

const expectUnavailable = (result: ReturnType<typeof opentofuAdapter>) => {
  expect(result.available).toBe(false);
  expect(typeof result.unavailableNote).toBe('string');
  expect((result.unavailableNote ?? '').length).toBeGreaterThan(0);
  expect(result.diagnostics).toEqual([]);
};

describe('opentofuAdapter', () => {
  it('maps {diagnostics:[…]} payloads field-for-field (severity/file/line/column/snippet)', () => {
    const result = opentofuAdapter({
      diagnostics: [
        {
          severity: 'error',
          message: 'Reference to undeclared variable "aws_subnet.id"',
          file: 'main.tf',
          line: 3,
          column: 5,
          snippet: 'subnet_id = aws_subnet.id',
        },
      ],
    });
    expect(result.available).toBe(true);
    expect(result.diagnostics).toHaveLength(1);
    expect(result.diagnostics[0]).toMatchObject({
      severity: 'error',
      message: 'Reference to undeclared variable "aws_subnet.id"',
      file: 'main.tf',
      line: 3,
      column: 5,
      snippet: 'subnet_id = aws_subnet.id',
      source: 'opentofu',
      fixable: false,
    });
  });

  it('accepts a bare array payload too', () => {
    const result = opentofuAdapter([
      { severity: 'warning', message: 'deprecated attribute', file: 'vars.tf', line: 1 },
    ]);
    expect(result.available).toBe(true);
    expect(result.diagnostics[0]).toMatchObject({
      severity: 'warning',
      file: 'vars.tf',
      line: 1,
      column: null,
      snippet: null,
      source: 'opentofu',
    });
  });

  it('replaces empty/whitespace messages with the placeholder', () => {
    const result = opentofuAdapter([
      { severity: 'error', message: '' },
      { severity: 'error', message: '   ' },
      { severity: 'error' },
    ]);
    expect(result.available).toBe(true);
    for (const diag of result.diagnostics) {
      expect(diag.message).toBe(MISSING_MESSAGE_PLACEHOLDER);
    }
  });

  it('flags format-related diagnostics as fixable', () => {
    const result = opentofuAdapter([{ severity: 'info', message: 'Format issues found' }]);
    expect(result.diagnostics[0].fixable).toBe(true);
  });

  it('degrades malformed payloads to an honest unavailable result', () => {
    expectUnavailable(opentofuAdapter(null));
    expectUnavailable(opentofuAdapter(undefined));
    expectUnavailable(opentofuAdapter('not-a-payload'));
    expectUnavailable(opentofuAdapter({}));
    expectUnavailable(opentofuAdapter({ diagnostics: 'nope' }));
  });
});

describe('ansibleLintAdapter', () => {
  it('maps matches[] entries (path/line/column/code/level/message)', () => {
    const result = ansibleLintAdapter({
      matches: [
        {
          path: 'site.yml',
          line: 4,
          column: 2,
          code: 'yaml[line-length]',
          level: 'error',
          message: 'Line too long',
        },
      ],
    });
    expect(result.available).toBe(true);
    expect(result.diagnostics[0]).toMatchObject({
      file: 'site.yml',
      line: 4,
      column: 2,
      code: 'yaml[line-length]',
      severity: 'error',
      message: 'Line too long',
      source: 'ansible-lint',
      fixable: false,
    });
  });

  it('accepts files[] with filename/rule_id and defaults severity to warning', () => {
    const result = ansibleLintAdapter({
      files: [{ filename: 'roles/web/tasks/main.yml', rule_id: 'no-changed-when', message: 'Should not use changed_when' }],
    });
    expect(result.available).toBe(true);
    expect(result.diagnostics[0]).toMatchObject({
      file: 'roles/web/tasks/main.yml',
      line: null,
      code: 'no-changed-when',
      severity: 'warning',
      source: 'ansible-lint',
      fixable: false,
    });
  });

  it('degrades malformed payloads to unavailable', () => {
    expectUnavailable(ansibleLintAdapter(null));
    expectUnavailable(ansibleLintAdapter('junk'));
    expectUnavailable(ansibleLintAdapter({ matches: 'nope' }));
  });
});

describe('ansibleSyntaxAdapter', () => {
  it('parses "<file>:<line>: <msg>" stderr lines', () => {
    const result = ansibleSyntaxAdapter('site.yml:12: unexpected token');
    expect(result.available).toBe(true);
    expect(result.diagnostics[0]).toMatchObject({
      file: 'site.yml',
      line: 12,
      severity: 'error',
      message: 'unexpected token',
      source: 'ansible-syntax',
      fixable: false,
    });
  });

  it('tolerates lines without a position (file-only errors)', () => {
    const result = ansibleSyntaxAdapter({ stderr: 'playbook.yml: FAILED!\n' });
    expect(result.available).toBe(true);
    expect(result.diagnostics).toHaveLength(1);
    expect(result.diagnostics[0]).toMatchObject({ file: 'playbook.yml', line: null, message: 'FAILED!' });
  });

  it('empty stderr means clean, missing text means unavailable', () => {
    expect(ansibleSyntaxAdapter('').available).toBe(true);
    expect(ansibleSyntaxAdapter('').diagnostics).toEqual([]);
    expectUnavailable(ansibleSyntaxAdapter(null));
    expectUnavailable(ansibleSyntaxAdapter(42));
  });
});

describe('chefCookstyleAdapter', () => {
  it('flattens files[].offenders[] into cookstyle diagnostics', () => {
    const result = chefCookstyleAdapter({
      files: [
        {
          path: 'recipes/default.rb',
          offenders: [{ message: 'Line is longer than 80 characters', line: 3, rule: 'Metrics/LineLength' }],
        },
      ],
    });
    expect(result.available).toBe(true);
    expect(result.diagnostics[0]).toMatchObject({
      file: 'recipes/default.rb',
      line: 3,
      code: 'Metrics/LineLength',
      severity: 'warning',
      message: 'Line is longer than 80 characters',
      source: 'cookstyle',
      fixable: false,
    });
  });

  it('tolerates a bare array of file records', () => {
    const result = chefCookstyleAdapter([{ path: 'a.rb', offenders: [] }]);
    expect(result.available).toBe(true);
    expect(result.diagnostics).toEqual([]);
  });

  it('degrades malformed payloads to unavailable', () => {
    expectUnavailable(chefCookstyleAdapter(null));
    expectUnavailable(chefCookstyleAdapter({}));
    expectUnavailable(chefCookstyleAdapter('oops'));
  });
});

describe('chefSyntaxAdapter', () => {
  it("'Syntax OK' means available with zero diagnostics", () => {
    const result = chefSyntaxAdapter('Syntax OK');
    expect(result.available).toBe(true);
    expect(result.diagnostics).toEqual([]);
  });

  it('parses "file:line: msg" stderr', () => {
    const result = chefSyntaxAdapter({ stderr: 'recipes/default.rb:7: syntax error found' });
    expect(result.available).toBe(true);
    expect(result.diagnostics[0]).toMatchObject({
      file: 'recipes/default.rb',
      line: 7,
      severity: 'error',
      message: 'syntax error found',
      source: 'chef-syntax',
      fixable: false,
    });
  });

  it('surfaces unparseable non-empty lines position-less rather than dropping them', () => {
    const result = chefSyntaxAdapter('ruby: command not found');
    expect(result.diagnostics[0]).toMatchObject({ file: null, line: null, message: 'ruby: command not found' });
  });

  it('degrades missing text to unavailable', () => {
    expectUnavailable(chefSyntaxAdapter(null));
    expectUnavailable(chefSyntaxAdapter({}));
  });
});

describe('puppetLintAdapter', () => {
  it('maps lint records (kind/file/line/column/message/check)', () => {
    const result = puppetLintAdapter([
      {
        kind: 'error',
        file: 'init.pp',
        line: 5,
        column: 1,
        message: 'scope code not allowed inside class',
        check: 'variable_is_not_literal',
      },
    ]);
    expect(result.available).toBe(true);
    expect(result.diagnostics[0]).toMatchObject({
      file: 'init.pp',
      line: 5,
      column: 1,
      severity: 'error',
      code: 'variable_is_not_literal',
      message: 'scope code not allowed inside class',
      source: 'puppet-lint',
      fixable: false,
    });
  });

  it('non-error kinds degrade to warning', () => {
    const result = puppetLintAdapter([{ kind: 'warning', message: 'docs without ref' }]);
    expect(result.diagnostics[0].severity).toBe('warning');
  });

  it('degrades malformed payloads to unavailable', () => {
    expectUnavailable(puppetLintAdapter(null));
    expectUnavailable(puppetLintAdapter('junk'));
    expectUnavailable(puppetLintAdapter({ findings: 'nope' }));
  });
});

describe('puppetParserAdapter', () => {
  it('parses "Could not parse … at line N" stderr', () => {
    const result = puppetParserAdapter(
      'Could not parse for environment production: Syntax error at } at line 3'
    );
    expect(result.available).toBe(true);
    expect(result.diagnostics[0]).toMatchObject({
      file: null,
      line: 3,
      severity: 'error',
      source: 'puppet-parser',
      fixable: false,
    });
    expect(result.diagnostics[0].message).toContain('Could not parse');
  });

  it('parses "file:line: msg" stderr and "at file:line" phrasing', () => {
    const result = puppetParserAdapter('init.pp:3: Syntax error\nCould not parse resource at site.pp:9');
    expect(result.diagnostics).toHaveLength(2);
    expect(result.diagnostics[0]).toMatchObject({ file: 'init.pp', line: 3, message: 'Syntax error' });
    expect(result.diagnostics[1]).toMatchObject({ file: 'site.pp', line: 9 });
  });

  it('degrades missing text to unavailable', () => {
    expectUnavailable(puppetParserAdapter(null));
    expectUnavailable(puppetParserAdapter(7));
  });
});

describe('toolDiagnosticsToProblems', () => {
  const diag = (overrides: Partial<ToolDiagnostic>): ToolDiagnostic => ({
    file: 'main.tf',
    line: 1,
    severity: 'error',
    message: 'boom',
    source: 'opentofu',
    ...overrides,
  });

  it('returns [] for non-array input and skips junk entries', () => {
    expect(toolDiagnosticsToProblems(null as unknown as ToolDiagnostic[])).toEqual([]);
    expect(toolDiagnosticsToProblems(undefined as unknown as ToolDiagnostic[])).toEqual([]);
    expect(toolDiagnosticsToProblems([null as unknown as ToolDiagnostic])).toEqual([]);
  });

  it('ids are "<source>-<index>" and fileScope is true exactly when line is null', () => {
    const problems = toolDiagnosticsToProblems([
      diag({}),
      diag({ line: null }),
    ]);
    expect(problems.map((problem) => problem.id)).toEqual(['opentofu-0', 'opentofu-1']);
    expect(problems[0].fileScope).toBe(false);
    expect(problems[1].fileScope).toBe(true);
  });

  it('builds the "source · code" chip only when a code exists', () => {
    const problems = toolDiagnosticsToProblems([
      diag({ source: 'ansible-lint', code: 'yaml[line-length]' }),
      diag({ source: 'ansible-lint' }),
      diag({ source: 'ansible-lint', code: '   ' }),
    ]);
    expect(problems[0].source).toBe('ansible-lint \u00b7 yaml[line-length]');
    expect(problems[1].source).toBe('ansible-lint');
    expect(problems[2].source).toBe('ansible-lint');
  });

  it('carries snippet, file, line (null preserved) and column through leniently', () => {
    const problems = toolDiagnosticsToProblems([
      diag({ file: 'main.tf', line: 9, column: 3, snippet: 'aws_subnet = x' }),
      diag({ file: '   ', line: null, column: null, snippet: null }),
    ]);
    expect(problems[0]).toMatchObject({ file: 'main.tf', line: 9, column: 3, snippet: 'aws_subnet = x' });
    expect(problems[1]).toMatchObject({ file: null, line: null, column: null, snippet: null });
  });

  it('coerces unknown severities and missing messages defensively', () => {
    const problems = toolDiagnosticsToProblems([
      { file: null, line: null, severity: 'fatal' as unknown as ToolDiagnostic['severity'], message: undefined as unknown as string, source: 'x' },
    ]);
    expect(problems[0].severity).toBe('warning');
    expect(problems[0].message).toBe('');
  });
});
