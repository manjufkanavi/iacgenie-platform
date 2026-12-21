// SPDX-License-Identifier: MPL-2.0
/**
 * SecurityPanel — Checkov + Trivy findings surface for the IDE Pro shell
 * (campaign T4).
 *
 * Pure presentation: every finding arrives via `findings`; the panel never
 * fetches, never infers severities and never invents rows. Severity colouring
 * comes EXCLUSIVELY from the shared mappers in ui/diagnosticsMarkers.ts
 * (`toSecuritySeverity` / `securitySourceChip`) — there is deliberately no
 * second severity/chip mapping in this file.
 *
 * Honesty rules (plan #6):
 *  - `disabled=true` or `scanStatus='off'` renders "security scanning disabled"
 *    (the backend 501 `_security_stage_enabled` case) — never fake findings.
 *  - An empty result set renders an honest empty state that distinguishes
 *    running / passed / failed / not-yet-run.
 *
 * Theme discipline (plan #7): styling exclusively via `var(--theme-*)` tokens;
 * `font-mono` for finding ids and file:line locators.
 */
import React from 'react';
import type { ProblemSeverity, SecurityFinding } from '../diagnosticsMarkers';
import { toSecuritySeverity, securitySourceChip } from '../diagnosticsMarkers';

export type SecurityScanStatus = 'idle' | 'running' | 'pass' | 'fail' | 'off';

export interface SecurityPanelProps {
  /** Findings as delivered by POST /api/tofu/<sid>/security (Finding.to_dict). */
  findings: SecurityFinding[];
  /** Commission the AI fix flow for one finding ("✦ Fix with AI"). */
  onFix: (finding: SecurityFinding) => void;
  /** Reveal the finding's location in the editor. */
  onGoToLine: (finding: SecurityFinding) => void;
  /** Keys of findings the user has ignored (see {@link securityFindingKey}). */
  ignoredKeys: Set<string>;
  /** Toggle the ignored state of one finding. */
  onIgnore: (key: string) => void;
  /** Lifecycle of the underlying scan; drives the honest status line. */
  scanStatus?: SecurityScanStatus;
  /** True when the backend security stage is disabled (501 gate). */
  disabled?: boolean;
}

/**
 * Stable identity of one finding for ignore bookkeeping. Position-less findings
 * collapse the trailing segments rather than padding them.
 */
export function securityFindingKey(finding: SecurityFinding): string {
  const scanner = typeof finding?.scanner === 'string' ? finding.scanner.trim() : '';
  const checkId = typeof finding?.check_id === 'string' ? finding.check_id.trim() : '';
  const file = typeof finding?.file === 'string' ? finding.file.trim() : '';
  const line =
    typeof finding?.line === 'number' && Number.isFinite(finding.line) ? String(finding.line) : '';
  return [scanner, checkId, file, line].filter(Boolean).join(':') || 'security';
}

/** Colour tokens per normalized severity — err/warn/ok, nothing else. */
const SEVERITY_COLORS: Record<ProblemSeverity, { fg: string; bg: string }> = {
  error: { fg: 'var(--theme-err)', bg: 'var(--theme-err-bg)' },
  warning: { fg: 'var(--theme-warn)', bg: 'var(--theme-warn-bg)' },
  info: { fg: 'var(--theme-ok)', bg: 'var(--theme-ok-bg)' },
};

/** Raw severity label for the badge (server vocabulary, upper-cased). */
const severityLabel = (raw: string | undefined | null): string => {
  const label = typeof raw === 'string' ? raw.trim().toUpperCase() : '';
  return label || 'UNKNOWN';
};

/** `file:line` locator with the missing tail omitted (never padded). */
const locate = (finding: SecurityFinding): string => {
  const parts: string[] = [];
  if (typeof finding.file === 'string' && finding.file.trim()) parts.push(finding.file.trim());
  if (typeof finding.line === 'number' && Number.isFinite(finding.line)) {
    parts.push(String(finding.line));
  }
  return parts.join(':');
};

/**
 * Tool attribution derived from the SHARED source chip: the chip is
 * `scanner · CHECK_ID`, so its leading segment IS the tool name. Never a
 * second classification table.
 */
const toolOf = (finding: SecurityFinding): string => {
  const chip = securitySourceChip(finding);
  const separator = chip.indexOf(' · ');
  return separator > 0 ? chip.slice(0, separator) : chip;
};

const TOOL_TILE_MATCHERS: ReadonlyArray<{ tool: string; matches: (value: string) => boolean }> = [
  { tool: 'Checkov', matches: (v) => v.includes('checkov') },
  { tool: 'Trivy', matches: (v) => v.includes('trivy') },
];

interface ToolSummary {
  tool: string;
  total: number;
  critical: number;
  high: number;
  medium: number;
  low: number;
}

const summarizeTools = (findings: SecurityFinding[]): ToolSummary[] =>
  TOOL_TILE_MATCHERS.map(({ tool, matches }) => {
    const summary: ToolSummary = { tool, total: 0, critical: 0, high: 0, medium: 0, low: 0 };
    for (const finding of findings) {
      if (!matches(toolOf(finding).toLowerCase())) continue;
      summary.total += 1;
      switch (severityLabel(finding.severity)) {
        case 'CRITICAL':
          summary.critical += 1;
          break;
        case 'HIGH':
          summary.high += 1;
          break;
        case 'MEDIUM':
          summary.medium += 1;
          break;
        case 'LOW':
          summary.low += 1;
          break;
        default:
          break;
      }
    }
    return summary;
  });

/** One scanner tile (Checkov / Trivy) — counts derived from findings only. */
const ScannerTile: React.FC<{
  summary: ToolSummary;
  scanStatus: SecurityScanStatus;
  disabled: boolean;
}> = ({ summary, scanStatus, disabled }) => {
  const breakdown = [
    summary.critical ? `${summary.critical} critical` : '',
    summary.high ? `${summary.high} high` : '',
    summary.medium ? `${summary.medium} medium` : '',
    summary.low ? `${summary.low} low` : '',
  ]
    .filter(Boolean)
    .join(' · ');

  let sub: string;
  if (disabled || scanStatus === 'off') sub = 'disabled';
  else if (scanStatus === 'running') sub = 'scanning…';
  else if (summary.total === 0) sub = 'no findings';
  else sub = breakdown || `${summary.total} findings`;

  return (
    <div
      data-testid={`security-tile-${summary.tool.toLowerCase()}`}
      className="flex-1 rounded-md px-3 py-2 min-w-0"
      style={{
        border: '1px solid var(--theme-line)',
        background: 'var(--theme-panel2)',
      }}
    >
      <div
        className="flex items-center gap-2 font-mono text-[11px] font-semibold truncate"
        style={{ color: 'var(--theme-tx)' }}
      >
        <span
          aria-hidden
          className="inline-block w-2 h-2 rounded-full shrink-0"
          style={{
            background:
              disabled || scanStatus === 'off'
                ? 'var(--theme-tx4)'
                : summary.total > 0
                  ? 'var(--theme-err)'
                  : 'var(--theme-ok)',
          }}
        />
        {summary.tool}
        <span className="ml-auto">{disabled || scanStatus === 'off' ? '—' : summary.total}</span>
      </div>
      <div className="text-[10px] mt-1 truncate" style={{ color: 'var(--theme-tx3)' }}>
        {sub}
      </div>
    </div>
  );
};

/** Honest status line for the empty/failure states — never a fake success. */
const emptyStateText = (scanStatus: SecurityScanStatus): string => {
  switch (scanStatus) {
    case 'running':
      return 'Security scan running…';
    case 'pass':
      return 'No findings — security scan passed.';
    case 'fail':
      return 'Security scan failed — no findings available.';
    default:
      return 'No security findings. Scan results will appear here once a scan completes.';
  }
};

const SecurityPanel: React.FC<SecurityPanelProps> = ({
  findings,
  onFix,
  onGoToLine,
  ignoredKeys,
  onIgnore,
  scanStatus = 'idle',
  disabled = false,
}) => {
  const list = Array.isArray(findings) ? findings : [];
  const scanningDisabled = disabled || scanStatus === 'off';
  const toolSummaries = summarizeTools(list);

  return (
    <div
      data-testid="security-panel"
      aria-label="Security panel"
      className="flex flex-col h-full min-h-0 overflow-y-auto"
      style={{ background: 'var(--theme-panel)', color: 'var(--theme-tx)' }}
    >
      {/* Scanner tiles */}
      <div className="flex gap-2 p-3 pb-0">
        {toolSummaries.map((summary) => (
          <ScannerTile
            key={summary.tool}
            summary={summary}
            scanStatus={scanStatus}
            disabled={scanningDisabled}
          />
        ))}
      </div>

      {/* Honest disabled state — backend 501 / _security_stage_enabled=false */}
      {scanningDisabled ? (
        <div
          data-testid="security-disabled"
          className="m-3 rounded-md px-3 py-2 text-[11.5px]"
          style={{
            border: '1px solid var(--theme-line)',
            background: 'var(--theme-panel2)',
            color: 'var(--theme-tx3)',
          }}
        >
          security scanning disabled
        </div>
      ) : list.length === 0 ? (
        /* Honest empty state — distinguishes running / pass / fail / idle */
        <div
          data-testid="security-empty"
          className="m-3 rounded-md px-3 py-2 text-[11.5px]"
          style={{
            border: '1px solid var(--theme-line)',
            background: 'var(--theme-panel2)',
            color: 'var(--theme-tx3)',
          }}
        >
          {emptyStateText(scanStatus)}
        </div>
      ) : (
        <div className="flex flex-col gap-2 p-3">
          {list.map((finding, index) => {
            const key = securityFindingKey(finding);
            const ignored = ignoredKeys instanceof Set && ignoredKeys.has(key);
            const severity = toSecuritySeverity(finding.severity);
            const colors = SEVERITY_COLORS[severity];
            const chip = securitySourceChip(finding);
            const locator = locate(finding);
            const canGoToLine =
              typeof finding.file === 'string' && finding.file.trim().length > 0;

            return (
              <div
                key={`${key}-${index}`}
                data-testid="security-finding"
                data-ignored={ignored ? 'true' : 'false'}
                className="rounded-lg px-3 py-2"
                style={{
                  border: '1px solid var(--theme-line)',
                  background: 'var(--theme-panel2)',
                  opacity: ignored ? 0.55 : 1,
                }}
              >
                <div className="flex items-center gap-2 min-w-0">
                  <span
                    data-testid="security-severity"
                    className="font-mono text-[9.5px] font-semibold px-1.5 py-0.5 rounded shrink-0"
                    style={{ color: colors.fg, background: colors.bg }}
                  >
                    {severityLabel(finding.severity)}
                  </span>
                  <span
                    data-testid="security-chip"
                    className="font-mono text-[10.5px] font-semibold truncate"
                    style={{
                      color: 'var(--theme-tx)',
                      textDecoration: ignored ? 'line-through' : undefined,
                    }}
                  >
                    {chip}
                  </span>
                  {locator ? (
                    <span
                      className="ml-auto font-mono text-[10px] truncate"
                      style={{ color: 'var(--theme-tx3)' }}
                    >
                      {locator}
                    </span>
                  ) : null}
                </div>

                <div
                  className="text-[11.5px] mt-1.5 leading-relaxed"
                  style={{ color: 'var(--theme-tx2)' }}
                >
                  {typeof finding.message === 'string' ? finding.message : ''}
                </div>

                <div className="flex items-center gap-2 mt-2">
                  <button
                    type="button"
                    onClick={() => onFix(finding)}
                    className="h-6 px-2.5 rounded-md text-[10.5px] font-semibold cursor-pointer"
                    style={{
                      border: '1px solid var(--theme-ai)',
                      background: 'var(--theme-ai-soft)',
                      color: 'var(--theme-ai)',
                    }}
                  >
                    ✦ Fix with AI
                  </button>
                  <button
                    type="button"
                    onClick={() => onIgnore(key)}
                    className="h-6 px-2.5 rounded-md text-[10.5px] font-semibold cursor-pointer"
                    style={{
                      border: '1px solid var(--theme-line2)',
                      background: 'var(--theme-panel)',
                      color: 'var(--theme-tx2)',
                    }}
                  >
                    {ignored ? 'Unignore' : 'Ignore'}
                  </button>
                  <button
                    type="button"
                    onClick={() => onGoToLine(finding)}
                    disabled={!canGoToLine || ignored}
                    title={locator || 'no file position'}
                    className="h-6 px-2.5 rounded-md text-[10.5px] font-semibold"
                    style={{
                      border: '1px solid var(--theme-line2)',
                      background: 'var(--theme-panel)',
                      color: 'var(--theme-tx2)',
                      cursor: canGoToLine && !ignored ? 'pointer' : 'not-allowed',
                      opacity: canGoToLine && !ignored ? 1 : 0.5,
                    }}
                  >
                    Go to line
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};

export default SecurityPanel;
