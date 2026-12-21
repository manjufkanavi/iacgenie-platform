// SPDX-License-Identifier: MPL-2.0
/**
 * DiffProposalCard — compact patch-proposal review card for the IDE Pro AI
 * Assistant panel (campaign T6; design reference: iacgenie-ui-sketches
 * 04-ide-pro `.proposal` with `.diff .dl.add/.dl.del/.dl.meta`).
 *
 * WHY NOT pipeline/RemediationProposalCard: that card is the full guarded-loop
 * decision surface (role gates, change windows, gate checklist, rollback, a
 * Monaco diff MODAL). The AI rail needs an INLINE unified-diff <pre> whose
 * Accept/Reject simply bubble to caller-owned callbacks (T9 wires them to
 * remediationService approve/reject or the stage-fix loop). Different shape,
 * different contract — hence this dedicated card.
 *
 * PRESENTATIONAL BY DESIGN: performs no fetching and never claims a patch was
 * applied. When no diff content exists (e.g. a StageFixProposalSummary rail
 * chip carries no hunks) it renders an honest "no diff content" note instead
 * of fabricating lines. Missing accept/reject handlers render disabled
 * controls with a visible reason.
 *
 * Theme discipline: styling exclusively via var(--theme-*) tokens.
 */
import React from 'react';

export interface DiffProposalFile {
  path: string;
  before: string;
  after: string;
}

export interface DiffProposalCardProps {
  /** Card header line (proposal title / stage-fix summary title). */
  title: string;
  /** Optional muted subtitle (proposal summary / attempt info). */
  summary?: string | null;
  /** Files whose before/after content should be rendered as a unified diff.
   *  Empty (or omitted) => honest "no diff content" note. */
  files?: DiffProposalFile[];
  onAccept?: () => void;
  onReject?: () => void;
  /** Short reason shown next to disabled controls (honesty rule). */
  disabledHint?: string | null;
}

type LineKind = 'meta' | 'add' | 'del' | 'ctx';

interface DiffLine {
  kind: LineKind;
  text: string;
}

/** Above this many input lines the O(n·m) LCS is skipped and every old line
 *  is shown removed / every new line added (still truthful, just coarser). */
const MAX_LCS_LINES = 800;

/** Classic LCS line diff → ordered remove/add/ctx lines. */
function diffLines(before: string, after: string): DiffLine[] {
  const b = before.length > 0 ? before.split('\n') : [];
  const a = after.length > 0 ? after.split('\n') : [];
  if (b.length > MAX_LCS_LINES || a.length > MAX_LCS_LINES) {
    return [
      ...b.map((text) => ({ kind: 'del' as const, text })),
      ...a.map((text) => ({ kind: 'add' as const, text })),
    ];
  }
  const n = b.length;
  const m = a.length;
  const dp: number[][] = Array.from({ length: n + 1 }, () =>
    new Array<number>(m + 1).fill(0)
  );
  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      dp[i][j] =
        b[i] === a[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (b[i] === a[j]) {
      out.push({ kind: 'ctx', text: b[i] });
      i += 1;
      j += 1;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      out.push({ kind: 'del', text: b[i] });
      i += 1;
    } else {
      out.push({ kind: 'add', text: a[j] });
      j += 1;
    }
  }
  while (i < n) {
    out.push({ kind: 'del', text: b[i] });
    i += 1;
  }
  while (j < m) {
    out.push({ kind: 'add', text: a[j] });
    j += 1;
  }
  return out;
}

const LINE_STYLE: Record<LineKind, React.CSSProperties> = {
  meta: { color: 'var(--theme-tx3)' },
  add: { background: 'var(--theme-ok-bg)', color: 'var(--theme-ok)' },
  del: { background: 'var(--theme-err-bg)', color: 'var(--theme-err)' },
  ctx: { color: 'var(--theme-tx2)' },
};

const DiffProposalCard: React.FC<DiffProposalCardProps> = ({
  title,
  summary,
  files = [],
  onAccept,
  onReject,
  disabledHint = null,
}) => {
  return (
    <article
      className="rounded-md border overflow-hidden"
      style={{ borderColor: 'var(--theme-line)', background: 'var(--theme-panel2)' }}
    >
      {/* header */}
      <header
        className="px-3 py-2 border-b"
        style={{ borderColor: 'var(--theme-line)' }}
      >
        <div
          className="font-mono text-xs font-semibold truncate"
          style={{ color: 'var(--theme-ai)' }}
          title={title}
        >
          {title}
        </div>
        {summary && (
          <p className="mt-0.5 text-[11px]" style={{ color: 'var(--theme-tx2)' }}>
            {summary}
          </p>
        )}
      </header>

      {/* unified diff — mono <pre>, one tinted line per row */}
      {files.length === 0 ? (
        <p
          className="px-3 py-2 text-[11px]"
          style={{ color: 'var(--theme-tx3)' }}
          data-testid="patch-proposal-no-diff"
        >
          No diff content provided yet — nothing has been written.
        </p>
      ) : (
        files.map((file) => {
          const lines: DiffLine[] = [
            { kind: 'meta', text: `--- ${file.path}` },
            { kind: 'meta', text: '+++ patched proposal' },
            ...diffLines(file.before, file.after),
          ];
          return (
            <pre
              key={file.path}
              className="m-0 py-2 overflow-x-auto text-[11px] leading-relaxed font-mono"
              data-testid={`patch-proposal-diff-${file.path}`}
            >
              {lines.map((line, idx) => (
                <div
                  key={`${file.path}:${idx}`}
                  className="px-3 whitespace-pre-wrap break-all"
                  style={LINE_STYLE[line.kind]}
                >
                  {/* Unified-diff gutter markers: - removed, + added, space ctx */}
                  {line.kind === 'del'
                    ? `-${line.text}`
                    : line.kind === 'add'
                      ? `+${line.text}`
                      : line.kind === 'ctx'
                        ? ` ${line.text}`
                        : line.text === ''
                          ? ' '
                          : line.text}
                </div>
              ))}
            </pre>
          );
        })
      )}

      {/* actions — Accept must route through the caller's real approve path;
          without a handler there is NOTHING to call, so the control is
          disabled with a visible reason (never a fake "applied"). */}
      <footer
        className="flex items-center gap-2 px-3 py-2 border-t"
        style={{ borderColor: 'var(--theme-line)' }}
      >
        <button
          type="button"
          onClick={onAccept}
          disabled={!onAccept}
          className="flex-1 rounded-md px-2 py-1.5 text-xs font-semibold border transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
          style={{
            borderColor: 'var(--theme-ok)',
            color: 'var(--theme-ok)',
            background: 'var(--theme-ok-bg)',
          }}
        >
          ✓ Accept patch
        </button>
        <button
          type="button"
          onClick={onReject}
          disabled={!onReject}
          className="flex-1 rounded-md px-2 py-1.5 text-xs font-semibold border transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
          style={{
            borderColor: 'var(--theme-line2)',
            color: 'var(--theme-tx2)',
            background: 'transparent',
          }}
        >
          Reject
        </button>
      </footer>
      {(!onAccept || !onReject) && disabledHint && (
        <p className="px-3 pb-2 text-[10px]" style={{ color: 'var(--theme-tx3)' }}>
          {disabledHint}
        </p>
      )}
    </article>
  );
};

export default DiffProposalCard;
export { DiffProposalCard };
