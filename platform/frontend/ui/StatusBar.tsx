// SPDX-License-Identifier: MPL-2.0
/**
 * StatusBar — 24px IDE status bar (T1 chrome skeleton).
 *
 * Renders connection state, active file info, and pipeline stage indicator.
 * All colors via --theme-* tokens for dark/light coherence.
 */
import React from 'react';

export interface StatusBarProps {
  /** Connection indicator: 'connected' | 'offline' | 'connecting'. */
  connection?: 'connected' | 'offline' | 'connecting';
  /** Active file name shown in the status bar. */
  activeFile?: string;
  /** Current pipeline stage label (e.g. 'plan', 'apply'). */
  stage?: string;
  /** Pipeline run status. */
  status?: 'idle' | 'running' | 'success' | 'error';
  /** T2: resolved language id shown as an override chip (absent/null → hidden). */
  language?: string | null;
  /** T2: opens the language-override popover when the chip is clicked. */
  onLanguageClick?: () => void;
  /** Additional className for the outer container. */
  className?: string;
}

const STATUS_COLOR: Record<string, string> = {
  idle: 'var(--theme-statusbar-text)',
  running: 'var(--theme-info)',
  success: 'var(--theme-ok)',
  error: 'var(--theme-err)',
};

const CONNECTION_LABEL: Record<string, string> = {
  connected: 'Connected',
  offline: 'Offline',
  connecting: 'Connecting…',
};

const StatusBar: React.FC<StatusBarProps> = ({
  connection = 'connected',
  activeFile,
  stage,
  status = 'idle',
  language,
  onLanguageClick,
  className = '',
}) => {
  return (
    <div
      className={`flex items-center h-6 px-3 shrink-0 select-none text-[11px] font-mono ${className}`}
      style={{
        background: 'var(--theme-statusbar-bg)',
        borderTop: '1px solid var(--theme-statusbar-border)',
        color: 'var(--theme-statusbar-text)',
      }}
      data-testid="ide-statusbar"
      role="status"
      aria-label="IDE status bar"
    >
      {/* Left segment: connection + stage */}
      <div className="flex items-center gap-3">
        <span className="flex items-center gap-1.5">
          <span
            className="w-1.5 h-1.5 rounded-full"
            style={{
              background:
                connection === 'connected'
                  ? 'var(--theme-ok)'
                  : connection === 'connecting'
                    ? 'var(--theme-warn)'
                    : 'var(--theme-err)',
            }}
            aria-hidden="true"
          />
          {CONNECTION_LABEL[connection] ?? connection}
        </span>
        {stage && (
          <span className="flex items-center gap-1">
            <span
              className="w-1.5 h-1.5 rounded-full"
              style={{ background: STATUS_COLOR[status] ?? STATUS_COLOR.idle }}
              aria-hidden="true"
            />
            {stage}
          </span>
        )}
      </div>

      {/* Spacer */}
      <div className="flex-1" />

      {/* Right segment: language chip + active file */}
      {language && (
        <button
          data-testid="ide-language-chip"
          onClick={onLanguageClick}
          title="Change language mode"
          className="hover:underline"
          style={{ color: 'var(--theme-statusbar-text)' }}
        >
          {language}
        </button>
      )}
      {activeFile && (
        <span className="truncate max-w-[240px]" title={activeFile}>
          {activeFile}
        </span>
      )}
    </div>
  );
};

export default StatusBar;