// SPDX-License-Identifier: MPL-2.0
/**
 * T4 — sketch 13 `.console` / `.log-line` / `.tag.*` (card T4): tagged,
 * append-only execution console for the selected directory's pipeline panel.
 * Tag pills are colored per theme tokens only (tofu=info, ansible=ok,
 * chef=warn, puppet=ai-soft/syn-kw, sys=tx4/panel2); line kinds ok/warn/err
 * recolor the message via --theme-ok / --theme-warn / --theme-err. Appending
 * a line auto-scrolls the container to the bottom. Unwired until T5.
 */
import { useEffect, useRef } from 'react';

export type ConsoleTag = 'tofu' | 'ansible' | 'chef' | 'puppet' | 'sys';
export type ConsoleKind = 'cmd' | 'ok' | 'warn' | 'err';

export interface ConsoleLine {
  tag: ConsoleTag;
  text: string;
  kind?: ConsoleKind;
}

export interface TrackConsoleProps {
  lines: ConsoleLine[];
}

const MONO = 'ui-monospace, "SF Mono", Menlo, monospace';

/** Sketch `.tag.<tool>` palette — tokens only, never literals. */
const TAG_STYLE: Record<ConsoleTag, { color: string; background: string }> = {
  tofu: { color: 'var(--theme-info)', background: 'var(--theme-info-bg)' },
  ansible: { color: 'var(--theme-ok)', background: 'var(--theme-ok-bg)' },
  chef: { color: 'var(--theme-warn)', background: 'var(--theme-warn-bg)' },
  puppet: { color: 'var(--syn-kw)', background: 'var(--theme-ai-soft)' },
  sys: { color: 'var(--theme-tx4)', background: 'var(--theme-panel2)' },
};

/** Sketch `.log-line.cmd/.ok/.warn` + err extension — message recolor tokens. */
const KIND_COLOR: Record<ConsoleKind, string | undefined> = {
  cmd: 'var(--theme-tx)',
  ok: 'var(--theme-ok)',
  warn: 'var(--theme-warn)',
  err: 'var(--theme-err)',
};

export default function TrackConsole({ lines }: TrackConsoleProps) {
  const scrollRef = useRef<HTMLDivElement>(null);

  // Auto-scroll to bottom whenever a line is appended.
  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [lines]);

  return (
    <div
      ref={scrollRef}
      data-testid="track-console"
      className="flex-1 overflow-y-auto py-2 px-[14px]"
      style={{
        borderTop: '1px solid var(--theme-line)',
        fontFamily: MONO,
        fontSize: 11.5,
        lineHeight: 1.65,
      }}
    >
      {lines.map((line, index) => (
        <div
          key={`${index}:${line.tag}:${line.text}`}
          data-testid="console-line"
          data-tag={line.tag}
          data-kind={line.kind ?? ''}
          className="flex gap-2 whitespace-pre-wrap"
          style={{
            color: (line.kind ? KIND_COLOR[line.kind] : undefined) ?? 'var(--theme-tx2)',
            fontWeight: line.kind === 'cmd' ? 600 : 400,
          }}
        >
          <span
            className="shrink-0 text-center rounded font-extrabold text-[9px] self-start mt-px"
            style={{ ...TAG_STYLE[line.tag], flex: '0 0 52px', padding: '1.5px 0' }}
          >
            {line.tag}
          </span>
          <span>{line.text}</span>
        </div>
      ))}
    </div>
  );
}
