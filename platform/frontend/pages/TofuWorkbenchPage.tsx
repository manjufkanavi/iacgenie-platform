/**
 * TofuWorkbenchPage — deterministic demo harness for the VFY-1.4 workspace panel.
 *
 * There is no LLM in the loop: the page reads whatever the sandbox already holds
 * through the VFY-1.4 endpoints (status → file list → individual file bodies) and
 * hands the result to `MonacoWorkspacePanel`. Anything the server refuses to tell
 * us surfaces as an honest error banner instead of placeholder code.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import toast from 'react-hot-toast';
import { AlertTriangle, ChevronDown, ChevronUp, Loader2, RefreshCw, Wrench } from 'lucide-react';
import MonacoWorkspacePanel from '../ui/MonacoWorkspacePanel';
import { getTofuStatus, readTofuFile } from '../services/tofuSessionService';
import type { GeneratedFile } from '../types';

const DEFAULT_SESSION = 'demo-tofu';
const MAX_FILES_LOADED = 50;
const MAX_LOG_ENTRIES = 50;

interface WorkbenchLogEntry {
  stage: string;
  status: string;
  message: string;
}

const languageForPath = (path: string): string => {
  const ext = path.split('.').pop()?.toLowerCase() ?? '';
  if (ext === 'tf' || ext === 'tfvars') return 'hcl';
  if (ext === 'json') return 'json';
  return 'plaintext';
};

const severityClasses = (status: string): string => {
  const normalized = (status || '').toLowerCase();
  if (normalized === 'error') return 'text-red-500';
  if (normalized === 'success') return 'text-emerald-500';
  if (normalized === 'running') return 'text-blue-500';
  return 'text-slate-500 dark:text-slate-400';
};

const TofuWorkbenchPage: React.FC = () => {
  const [searchParams] = useSearchParams();
  const sessionId = searchParams.get('session') || DEFAULT_SESSION;

  const [generatedFiles, setGeneratedFiles] = useState<GeneratedFile[]>([]);
  const [selectedFile, setSelectedFile] = useState<GeneratedFile | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [logs, setLogs] = useState<WorkbenchLogEntry[]>([]);
  const [logOpen, setLogOpen] = useState(true);

  const appendLog = useCallback((entry: unknown) => {
    if (!entry || typeof entry !== 'object') return;
    const candidate = entry as { stage?: unknown; status?: unknown; message?: unknown };
    setLogs((previous) =>
      [
        ...previous,
        {
          stage: typeof candidate.stage === 'string' ? candidate.stage : 'tofu',
          status: typeof candidate.status === 'string' ? candidate.status : 'info',
          message: typeof candidate.message === 'string' ? candidate.message : '',
        },
      ].slice(-MAX_LOG_ENTRIES)
    );
  }, []);

  const loadSession = useCallback(async (): Promise<void> => {
    setIsLoading(true);
    setLoadError(null);
    try {
      const status = await getTofuStatus(sessionId);
      const paths = (status.files || []).slice(0, MAX_FILES_LOADED);
      const loaded: GeneratedFile[] = [];
      for (const path of paths) {
        if (typeof path !== 'string' || !path) continue;
        try {
          const content = await readTofuFile(sessionId, path);
          loaded.push({ name: path, language: languageForPath(path), content });
        } catch (err) {
          // Per-file failure is reported, never papered over with empty content.
          const reason = err instanceof Error ? err.message : String(err);
          setLoadError(`Could not read ${path}: ${reason}`);
        }
      }
      setGeneratedFiles(loaded);
      setSelectedFile((previous) => {
        if (previous) {
          const stillThere = loaded.find((file) => file.name === previous.name);
          if (stillThere) return stillThere;
        }
        return loaded.length > 0 ? loaded[0] : null;
      });
      appendLog({
        stage: 'tofu_workbench',
        status: 'info',
        message: `Loaded ${loaded.length} file(s) from session ${sessionId}.`,
      });
    } catch (err) {
      const reason = err instanceof Error ? err.message : String(err);
      setLoadError(reason);
      setGeneratedFiles([]);
      setSelectedFile(null);
      appendLog({ stage: 'tofu_workbench', status: 'error', message: reason });
    } finally {
      setIsLoading(false);
    }
  }, [appendLog, sessionId]);

  useEffect(() => {
    void loadSession();
  }, [loadSession]);

  const fileCount = generatedFiles.length;
  const visibleLogs = useMemo(() => logs.slice(-MAX_LOG_ENTRIES), [logs]);

  return (
    <div className="flex flex-col h-full min-h-0 gap-3">
      {/* Slim toolbar */}
      <div className="flex flex-wrap items-center gap-3 px-4 py-2.5 rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 shrink-0">
        <span className="flex items-center gap-2 text-sm font-bold text-slate-900 dark:text-slate-100">
          <Wrench size={15} className="text-orange-500" />
          Tofu Workbench
        </span>
        <span className="text-xs font-mono text-slate-500 dark:text-slate-400">session: {sessionId}</span>
        <span className="text-xs font-mono text-slate-500 dark:text-slate-400">{fileCount} file(s)</span>
        {isLoading && (
          <span className="flex items-center gap-1.5 text-xs text-slate-500 animate-pulse">
            <Loader2 size={13} className="animate-spin" />
            Loading sandbox…
          </span>
        )}
        <button
          type="button"
          onClick={() => { void loadSession(); }}
          disabled={isLoading}
          className="ml-auto flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-orange-500 text-white hover:bg-orange-600 disabled:opacity-50 disabled:cursor-not-allowed active:scale-95 transition-all"
        >
          <RefreshCw size={12} />
          Reload
        </button>
      </div>

      {loadError && (
        <div
          role="alert"
          className="flex items-start gap-2 px-4 py-2.5 rounded-lg border border-red-300 dark:border-red-900/60 bg-red-50 dark:bg-red-950/20 text-xs text-red-600 dark:text-red-400 shrink-0"
        >
          <AlertTriangle size={14} className="mt-0.5 shrink-0" />
          <span className="font-mono break-words">{loadError}</span>
        </div>
      )}

      {/* Workspace */}
      <div className="flex-1 min-h-0 rounded-lg border border-slate-200 dark:border-slate-800 overflow-hidden">
        <MonacoWorkspacePanel
          className="flex-1"
          workspaceId={sessionId}
          files={generatedFiles}
          selectedFile={selectedFile}
          onFileSelect={setSelectedFile}
          themeMode="dark"
          onAddLog={appendLog}
          onFixWithAi={(stage) => toast.success(`AI-fix requested for ${stage} (workbench)`)}
        />
      </div>

      {/* Collapsible log strip */}
      <div className="shrink-0 rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/70 overflow-hidden">
        <button
          type="button"
          onClick={() => setLogOpen((previous) => !previous)}
          aria-expanded={logOpen}
          className="w-full flex items-center gap-2 px-4 h-9 text-left hover:bg-slate-100 dark:hover:bg-slate-800/60 transition-colors"
        >
          {logOpen ? (
            <ChevronDown size={14} className="text-slate-500" />
          ) : (
            <ChevronUp size={14} className="text-slate-500" />
          )}
          <span className="text-xs font-semibold text-slate-700 dark:text-slate-300">Activity</span>
          <span className="ml-auto text-[10px] font-mono text-slate-500">{visibleLogs.length} entries</span>
        </button>
        {logOpen && (
          <div className="max-h-40 overflow-y-auto border-t border-slate-200 dark:border-slate-800 px-4 py-2 space-y-1">
            {visibleLogs.length === 0 ? (
              <p className="text-xs text-slate-500">No activity yet.</p>
            ) : (
              visibleLogs.map((entry, index) => (
                <p key={`${entry.stage}-${index}`} className="text-[11px] font-mono leading-relaxed">
                  <span className={severityClasses(entry.status)}>[{entry.status}]</span>
                  <span className="text-slate-500 dark:text-slate-500"> {entry.stage}: </span>
                  <span className="text-slate-700 dark:text-slate-300">{entry.message}</span>
                </p>
              ))
            )}
          </div>
        )}
      </div>
    </div>
  );
};

export default TofuWorkbenchPage;
