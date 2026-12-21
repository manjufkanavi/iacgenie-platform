// SPDX-License-Identifier: MPL-2.0
/**
 * ScmPanel — Source Control panel for the IDE Pro shell (campaign T5).
 *
 * Scope decision (plan risk R1, already made): v1 is a commit box over the
 * single verified backend seam POST /api/git/commit + a repo picker built on
 * the existing gitRepositoryService. The backend has NO branch/ahead-behind/
 * changed-files/status endpoint anywhere in routers/git.py, so those rows
 * render HONEST "unavailable" placeholders — never fabricated M/U rows.
 *
 * Theme discipline (plan #7): styling exclusively via var(--theme-*) tokens;
 * the commit message box uses font-mono (JetBrains Mono) per the sketch's
 * .scm-msg textarea.
 */
import { useCallback, useEffect, useState } from 'react';
import { gitRepositoryService } from '../../services/gitRepositoryService';
import { commit as gitCommit } from '../../services/gitCommitService';
import type { GitRepository } from '../../services/db/adapters/IDatabaseAdapter';

export interface ScmPanelProps {
  /** Project whose git repositories feed the picker. */
  projectId?: string;
  /** Fired after a successful commit so the host can refresh state. */
  onCommitted?: () => void;
}

type Note = { kind: 'ok' | 'err'; text: string };

const UNAVAILABLE_BRANCH = 'branch — unavailable (workspace status endpoint pending)';
const UNAVAILABLE_CHANGED_FILES =
  'changed files — unavailable (workspace status endpoint pending)';

export default function ScmPanel({ projectId, onCommitted }: ScmPanelProps) {
  const [repos, setRepos] = useState<GitRepository[]>([]);
  const [reposError, setReposError] = useState<string | null>(null);
  const [activeRepoId, setActiveRepoId] = useState<string>('');
  const [message, setMessage] = useState('');
  const [committing, setCommitting] = useState(false);
  const [note, setNote] = useState<Note | null>(null);

  // Load the repo list from the EXISTING service when a project is known.
  useEffect(() => {
    let cancelled = false;
    if (!projectId) {
      setRepos([]);
      setReposError(null);
      return;
    }
    (async () => {
      try {
        const list = await gitRepositoryService.listGitRepositories(projectId);
        if (cancelled) return;
        setRepos(list);
        setReposError(null);
        setActiveRepoId((prev) =>
          prev && list.some((r) => r.id === prev) ? prev : list[0]?.id ?? '',
        );
      } catch (err) {
        if (cancelled) return;
        setRepos([]);
        setReposError(err instanceof Error ? err.message : String(err));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [projectId]);

  const activeRepo = repos.find((r) => r.id === activeRepoId) ?? null;

  const handleCommit = useCallback(async () => {
    const trimmed = message.trim();
    if (!trimmed || !projectId || committing) return;
    setCommitting(true);
    setNote(null);
    try {
      const result = await gitCommit(projectId, {
        message: trimmed,
        ...(activeRepo ? { repoConfigId: activeRepo.id } : {}),
        ...(activeRepo?.branch ? { branch: activeRepo.branch } : {}),
      });
      setNote({ kind: 'ok', text: `committed ${result.commit_sha || result.commit_id}` });
      setMessage('');
      onCommitted?.();
    } catch (err) {
      setNote({
        kind: 'err',
        text: err instanceof Error ? err.message : 'commit failed',
      });
    } finally {
      setCommitting(false);
    }
  }, [message, projectId, activeRepo, committing, onCommitted]);

  return (
    <div
      data-testid="scm-panel"
      style={{
        display: 'flex',
        flexDirection: 'column',
        gap: 10,
        padding: 12,
        background: 'var(--theme-panel)',
        color: 'var(--theme-tx1, var(--theme-statusbar-text))',
        height: '100%',
        boxSizing: 'border-box',
        overflowY: 'auto',
      }}
    >
      <div
        data-testid="scm-section-title"
        style={{
          fontSize: 11,
          fontWeight: 600,
          letterSpacing: '0.08em',
          textTransform: 'uppercase',
          color: 'var(--theme-tx3, var(--theme-toolbar-fg))',
        }}
      >
        Source Control
      </div>

      {/* Repo picker over the existing gitRepositoryService */}
      <label
        htmlFor="scm-repo-select"
        style={{ fontSize: 11, color: 'var(--theme-tx3, var(--theme-toolbar-fg))' }}
      >
        Repository
      </label>
      {!projectId ? (
        <div
          data-testid="scm-repo-empty"
          style={{ fontSize: 12, color: 'var(--theme-tx4, var(--theme-tab-inactive-text))' }}
        >
          no project selected — repository list unavailable
        </div>
      ) : reposError ? (
        <div
          data-testid="scm-repo-error"
          style={{ fontSize: 12, color: 'var(--theme-err)' }}
        >
          {reposError}
        </div>
      ) : (
        <select
          id="scm-repo-select"
          data-testid="scm-repo-select"
          value={activeRepoId}
          onChange={(e) => setActiveRepoId(e.target.value)}
          disabled={repos.length === 0}
          style={{
            background: 'var(--theme-bg)',
            color: 'var(--theme-tx1, var(--theme-statusbar-text))',
            border: '1px solid var(--theme-line)',
            borderRadius: 4,
            padding: '6px 8px',
            fontSize: 12,
          }}
        >
          {repos.length === 0 ? (
            <option value="">no repositories configured</option>
          ) : (
            repos.map((repo) => (
              <option key={repo.id} value={repo.id}>
                {repo.repo_url || repo.id}
              </option>
            ))
          )}
        </select>
      )}

      {/* Branch row — honest placeholder unless the repo record exposes one */}
      <div
        data-testid="scm-branch-row"
        className="font-mono text-[11px]"
        style={{
          display: 'flex',
          gap: 8,
          alignItems: 'center',
          color: activeRepo?.branch
            ? 'var(--theme-ok)'
            : 'var(--theme-tx4, var(--theme-tab-inactive-text))',
        }}
      >
        <span aria-hidden>⎇</span>
        <span>{activeRepo?.branch || UNAVAILABLE_BRANCH}</span>
      </div>

      {/* Ahead/behind — no backend endpoint exists; do NOT fabricate counts */}
      <div
        data-testid="scm-ahead-behind"
        style={{
          fontSize: 11,
          color: 'var(--theme-tx4, var(--theme-tab-inactive-text))',
        }}
      >
        ahead/behind — unavailable (workspace status endpoint pending)
      </div>

      {/* Changed files — honest placeholder; NO fake M/U rows */}
      <div
        data-testid="scm-changed-files"
        style={{
          fontSize: 12,
          padding: '10px 8px',
          border: '1px dashed var(--theme-line)',
          borderRadius: 4,
          color: 'var(--theme-tx4, var(--theme-tab-inactive-text))',
        }}
      >
        {UNAVAILABLE_CHANGED_FILES}
      </div>

      {/* Commit box — mono textarea + Commit button disabled without message */}
      <textarea
        data-testid="scm-commit-message"
        className="font-mono"
        placeholder="Commit message…"
        aria-label="Commit message"
        value={message}
        onChange={(e) => setMessage(e.target.value)}
        rows={3}
        style={{
          resize: 'vertical',
          background: 'var(--theme-bg)',
          color: 'var(--theme-tx1, var(--theme-statusbar-text))',
          border: '1px solid var(--theme-line)',
          borderRadius: 4,
          padding: 8,
          fontSize: 12,
          lineHeight: 1.5,
        }}
      />
      <div style={{ display: 'flex', gap: 8 }}>
        <button
          type="button"
          data-testid="scm-commit-button"
          onClick={handleCommit}
          disabled={!message.trim() || committing}
          style={{
            background: 'var(--theme-brand, var(--theme-ai))',
            color: 'var(--theme-bg)',
            border: 'none',
            borderRadius: 4,
            padding: '6px 14px',
            fontSize: 12,
            fontWeight: 600,
            cursor: message.trim() && !committing ? 'pointer' : 'default',
            opacity: message.trim() && !committing ? 1 : 0.5,
          }}
        >
          {committing ? 'Committing…' : 'Commit'}
        </button>
      </div>

      {note && (
        <div
          data-testid="scm-note"
          role="status"
          style={{
            fontSize: 11,
            color: note.kind === 'ok' ? 'var(--theme-ok)' : 'var(--theme-err)',
          }}
        >
          {note.text}
        </div>
      )}
    </div>
  );
}
