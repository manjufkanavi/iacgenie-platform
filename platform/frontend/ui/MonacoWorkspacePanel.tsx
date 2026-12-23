// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertCircle, Lock, ShieldCheck, X } from 'lucide-react';
import toast from 'react-hot-toast';
import * as monaco from 'monaco-editor';
import Editor, { DiffEditor, loader } from '@monaco-editor/react';

// Supply the bundled Monaco instance directly to @monaco-editor/react. No CDN
// `paths.vs` pin: the installed monaco-editor is 0.58.x, and a stale CDN pin
// (previously 0.45.0) would mismatch the bundled API/workers. Passing the
// instance means the library never loads Monaco from a CDN at all.
loader.config({ monaco });

// Register the HCL language and the custom themes at MODULE SCOPE — i.e. when
// this lazy chunk is evaluated, strictly BEFORE any <Editor> mounts. Defining
// them inside a useEffect raced the editor's initial theme application: if
// <Editor theme="iacgenieLight"> mounted before the effect ran, Monaco could
// not resolve the theme name and silently kept the plain default vs/vs-dark
// look for the entire session (the `theme` prop is applied once, at creation,
// and is not re-applied when defineTheme later runs). That race is exactly the
// "editor looks old/default" symptom. Both calls are idempotent, so this is
// also safe under HMR / re-import.
registerHCLLanguage();
// T6: Ruby/Puppet Monarch tokenizers and the quick-fix code-action provider —
// same module-scope idempotent-registration rationale as the block above.
registerRubyLanguage();
registerPuppetLanguage();
// T2: Chef/Ansible Monarch languages — same module-scope idempotent rationale.
registerChefLanguage(); registerAnsibleLanguage();
registerIacgenieCodeActions();
monaco.editor.defineTheme('iacgenieHclDark', iacgenieHclDark);
monaco.editor.defineTheme('iacgenieHclLight', iacgenieHclLight);
// P3b: Primer-tuned light theme used when the app theme is light.
monaco.editor.defineTheme('iacgenieLight', iacgenieLight);

import { GeneratedFile, ValidationIssue } from '@/types';
import { resolveLanguage, registerHCLLanguage, registerRubyLanguage, registerPuppetLanguage, registerChefLanguage, registerAnsibleLanguage, iacgenieHclDark, iacgenieHclLight, iacgenieLight } from './monaco-themes';
import { useThemeStore } from '../store/useThemeStore';
import { workflowService } from '@/workflowService';
import { Skeleton } from './Skeleton';
import CmApplyConfirmModal from './CmApplyConfirmModal';
import type { CmTool } from './CmApplyConfirmModal';
import { resolvePipeline, TRACK_TITLES } from '../constants/stagePipelines';
import type { ToolId } from '../constants/stagePipelines';
import { useStageRuns } from '../hooks/useStageRuns';
import {
  MARKER_OWNER,
  cmAdvisoriesToProblems,
  diagnosticsToFileMarkers,
  markerEligibleProblems,
  opentofuAdapter,
  pickMarkerKey,
  securityFindingsToProblems,
  shouldDropStaleMarkers,
  toProblemSeverity,
  toolDiagnosticsToProblems,
} from './diagnosticsMarkers';
import type { CmLintAdvisory, IMarkerData, NormalizedProblem, SecurityFinding } from './diagnosticsMarkers';
// T6: quick-fix code actions — pure builder unit-tested in isolation; hosts
// inject handlers via setCodeActionHandlers (see the handler effect below).
import { setCodeActionHandlers, registerIacgenieCodeActions } from './codeActions';
import RepairDiffModal from '../pipeline/RepairDiffModal';
import type { RepairAttemptMeta, RepairHistoryRow } from '../pipeline/RepairDiffModal';
import { computeFileDiffs } from '../pipeline/repairDiffUtils';
import type { RepairFileDiff } from '../pipeline/repairDiffUtils';
import { getTofuStatus, getSnapshotFiles, readTofuFile, revertSnapshot } from '../services/tofuSessionService';
import { classifyTofuHttpFailure } from '../hooks/useTofuStages';
import type { TofuUiStageId, PlanApprovalState } from '../hooks/useTofuStages';
import { approveTofuPlan, getTofuPlan, TofuPlanError } from '../services/tofuPlanService';
import type { TofuPlanResponse } from '../services/tofuPlanService';
// VFY-3.4: the simulated-apply experience (Floci local AWS emulator) plus the single
// shared SIMULATED watermark token consumed by BOTH reserved badge slots.
import { SimApplyConfirmModal } from './SimulatedApplySection';
// P2c — "Fix with AI" for security findings (guarded remediation loop).
import { createSecurityFixProposal, getProposal } from '../services/remediationService';
import type { RemediationProposal } from '../services/remediationService';
// T8 — bounded stage-fix review loop (proposal card + auto re-verify).
import StageFixProposalCard from '../components/StageFixProposalCard';
import {
  requestStageFix,
  computeContentSha256,
  StageFixError,
  STAGE_FIX_STALE_CONTEXT,
  STAGE_FIX_ATTEMPT_CAP_EXCEEDED,
} from '../services/stageFixService';
import type { StageFixProposal, StageFixProposalSummary } from '../services/stageFixService';
import { applyHunks, hunkStartLine } from '../pipeline/hunkApply';

/** How many retained snapshots we replay before admitting defeat (VFY-1.4). */
const SNAPSHOT_PROBE_LIMIT = 5;
/** Backend stage names accepted by the repair "Retry" button. */
const RETRYABLE_STAGES: Record<string, TofuUiStageId> = {
  fmt: 'format',
  init: 'init',
  validate: 'validate',
  plan: 'plan',
  apply: 'apply',
};

/** GT-3 §4: the non-2xx codes a user can act on — forbidden / gone / human gate. */
const SESSION_NOTICE_STATUSES: number[] = [403, 404, 409];

/**
 * T3 (campaign): run-state snapshot egressed to the IDE Runbar host. The panel
 * stays the owner of execution; this is a read-only projection of its EXISTING
 * ribbon/stage state, emitted through the same callback discipline as
 * onStageFixProposalsChange / onPlanSummaryChange.
 */
export interface RunbarState {
  /** Project CM election the panel resolved tracks for ('ansible'|'chef'|'puppet'|null). */
  cmTool: string | null;
  /** Per-stage-id run state keyed by bare stage id (infra track wins shared ids). */
  stageStates: Record<string, { status: string; running?: boolean }>;
  /** Security scan status projected from the tofu `security` stage. */
  scanStatus: 'idle' | 'running' | 'pass' | 'fail' | 'off';
  /** First requiresApproval stage whose prerequisites passed but which has not yet succeeded/started. */
  pendingApprovalStageId?: string | null;
  /**
   * T2 (egress): per-tool truth — keyed by ToolId, then stage id. Gives the
   * host disambiguation for shared stage ids across tracks without changing
   * the legacy `stageStates` shape above.
   */
  tracks?: Record<string, Record<string, { status: string; running?: boolean }>>;
}

interface MonacoWorkspacePanelProps {
  workspaceId?: string;
  files: GeneratedFile[];
  selectedFile: GeneratedFile | null;
  onFileSelect: (file: GeneratedFile) => void;
  onCodeChange?: (content: string) => void;
  isValidationRunning?: boolean;
  validationIssues?: ValidationIssue[];
  /** T11: empty-state CTA handler. Optional — the button renders even when undefined. */
  onEmptyStateCta?: () => void;
  themeMode?: 'dark' | 'light';
  className?: string;
  onAddLog?: (log: any) => void;
  onFixWithAi?: (stageId: string, errorLog: string) => void;
  gitRepos?: any[];
  /** P2c: project the security-fix proposal is commissioned against. */
  projectId?: string | null;
  /** T2: project CM election ('ansible'|'chef'|'puppet'|'none') — resolves the StageRunner tracks. Absent → infra track only. */
  cmTool?: string | null;
  /** T2: manual language override from the StatusBar chip popover (null/undefined → auto-detect). */
  languageOverride?: string | null;
  /** T2: reports the auto-resolved language for the active file (StatusBar chip). */
  onResolvedLanguage?: (lang: string) => void;
  /**
   * F5 (t_5642a0b1): CM lint advisories (ansible-lint / cookstyle /
   * puppet-lint) flowing into the Problems pane's Lint group as non-blocking
   * info rows with NO fix affordances. Optional — absent/null keeps behaviour
   * byte-identical. No backend event carries these yet; the intended feeder
   * is documented on cmAdvisoriesToProblems (ui/diagnosticsMarkers.ts) and in
   * the commit body: a future CM_ADVISORIES frame from the cm_stages
   * SessionEventBridge, surfaced via the pipeline WebSocket.
   */
  cmAdvisories?: CmLintAdvisory[] | null;
  /**
   * T8: fires on every stage-fix phase transition with the structured chip
   * summaries (GeneratorUI forwards them to the AiSidePanel rail). No global
   * store — props-driven like the rest of the shell.
   */
  onStageFixProposalsChange?: (p: StageFixProposalSummary[]) => void;
  /**
   * T6: fires when the operator picks "Deploy…" from the ribbon overflow menu
   * (the filled header Deploy Now button moved there). GeneratorUI opens its
   * inline deploy-confirm panel in response. Optional — absent hides nothing,
   * the item just becomes a no-op.
   */
  onRequestDeploy?: () => void;
  /**
   * T10: fires whenever the loaded tofu plan summary changes (add/change/
   * destroy counts + approval flag) or clears (null when no plan is loaded).
   * GeneratorUI forwards it to the AiSidePanel rail's PLAN SUMMARY block.
   * Optional — absent keeps behaviour byte-identical.
   */
  onPlanSummaryChange?: (s: { add: number; change: number; destroy: number; approved: boolean } | null) => void;
  /**
   * T3: fires whenever the panel's existing ribbon/stage run state changes
   * (stage statuses, security-scan projection, pending approval node) so the
   * IDE Runbar can render without owning execution. Optional — absent keeps
   * behaviour byte-identical (same discipline as onPlanSummaryChange).
   */
  onRunbarStateChange?: (s: RunbarState) => void;
  /**
   * T8: imperative reveal seam for external hosts (Security/Problems go-to-line).
   * Any change of `nonce` reveals + focuses the named file at the given line; a
   * file other than the selection is switched to first (pending-jump path).
   */
  revealTarget?: { file: string; line: number; nonce: number };
  /**
   * T8: imperative run-stage seam for external hosts (Runbar). Any change of
   * `nonce` routes the given stageId through the panel's EXISTING stage-execution
   * path (chip semantics: approval gates confirm first; everything else executes
   * via useStageRuns). The panel remains the sole owner of execution (R4).
   */
  /** `tool` (optional) qualifies the target track — that tool's stages are
   * searched FIRST; absent/unknown falls back to the legacy first-match order. */
  runStageRequest?: { stageId: string; nonce: number; tool?: string };
}

const MonacoWorkspacePanel: React.FC<MonacoWorkspacePanelProps> = ({
  workspaceId,
  files,
  selectedFile,
  onFileSelect,
  onCodeChange,
  validationIssues,
  onEmptyStateCta,
  themeMode: themeModeProp,
  className = '',
  onAddLog,
  onFixWithAi,
  projectId = null,
  cmTool = null,
  languageOverride = null,
  onResolvedLanguage,
  cmAdvisories = null,
  onStageFixProposalsChange,
  onPlanSummaryChange,
  onRunbarStateChange,
  revealTarget,
  runStageRequest,
}) => {
  // P3b (t_09bd9ab0): follow the app theme unless the caller pins themeMode.
  const appTheme = useThemeStore((s) => s.theme);
  const resolvedTheme = themeModeProp ?? appTheme;
  // Editor reference
  const editorRef = useRef<monaco.editor.IStandaloneCodeEditor | null>(null);
  const debounceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // VFY-1.4 mirrors. Declared up here because the (memoised) editor mount
  // callback below reads them; the values themselves are refreshed each render.
  const selectedFileRef = useRef<GeneratedFile | null>(selectedFile);
  selectedFileRef.current = selectedFile;
  const problemsRef = useRef<NormalizedProblem[]>([]);
  const applyMarkersRef = useRef<
    (list: NormalizedProblem[], fileName: string | null, originVersionId?: number) => void
  >(() => undefined);
  // T8: line-tinting companion of applyMarkersRef — same normalized feed, same
  // ref discipline (the memoised mount callback reaches it without capturing
  // bindings declared further down).
  const applyTintingsRef = useRef<(list: NormalizedProblem[], fileName: string | null) => void>(
    () => undefined
  );
  // Which editor instance owns the current decorations collection (a diff-mode
  // remount must not tint a stale widget).
  const tintOwnerRef = useRef<monaco.editor.IStandaloneCodeEditor | null>(null);
  const tintCollectionRef = useRef<monaco.editor.IEditorDecorationsCollection | null>(null);

  // States
  const [isDiffMode, setIsDiffMode] = useState(false);
  const [isOffline, setIsOffline] = useState(false);
  const [showConflictModal, setShowConflictModal] = useState(false);
  const [originalContentForDiff, setOriginalContentForDiff] = useState('');

  // File loading state
  const contentCacheRef = useRef<Map<string, string>>(new Map());
  const [loadingFiles, setLoadingFiles] = useState<Set<string>>(new Set());
  // T7: per-file save lifecycle replaces the coarse dirty flag.
  const [saveStates, setSaveStates] = useState<Record<string, 'unsaved'|'saving'|'saved'|'error'>>({});
  // Last content the SERVER acknowledged for each file (diff baseline source).
  const serverBaselineRef = useRef<Map<string,string>>(new Map());

  // Listen to network status
  useEffect(() => {
    const handleOffline = () => setIsOffline(true);
    const handleOnline = () => {
      setIsOffline(false);
      const offlineKeys = Object.keys(localStorage).filter(k => k.startsWith('iacgenie_offline:'));
      const legacyKey = localStorage.getItem('iacgenie_offline_files');
      if (offlineKeys.length > 0 || legacyKey) {
        setShowConflictModal(true);
      }
    };

    window.addEventListener('offline', handleOffline);
    window.addEventListener('online', handleOnline);

    return () => {
      window.removeEventListener('offline', handleOffline);
      window.removeEventListener('online', handleOnline);
    };
  }, []);

  // T7: legacy single-key backup (`iacgenie_offline_files`) from a previous
  // session surfaces as an "unsaved backup" conflict prompt. Deletion happens
  // in the conflict modal buttons once the user resolves it.
  useEffect(() => {
    const legacyKey = 'iacgenie_offline_files';
    if (localStorage.getItem(legacyKey)) {
      setShowConflictModal(true);
    }
  }, []);

  // HCL language + custom themes are registered at MODULE SCOPE (top of file),
  // before any <Editor> mounts — see the loader.config block above. A useEffect
  // here would race the editor's initial theme application, so it is intentionally
  // not used for theme/language registration.

  // Auto-select first file if none selected
  useEffect(() => {
    if (files.length > 0 && !selectedFile) {
      onFileSelect(files[0]);
    }
  }, [files, selectedFile, onFileSelect]);

  // Lazy-load file content when active file changes and content is missing
  useEffect(() => {
    if (!selectedFile) return;
    
    const cached = contentCacheRef.current.get(selectedFile.name);
    if (cached !== undefined) {
      if (editorRef.current && editorRef.current.getValue() !== cached) {
        editorRef.current.setValue(cached);
      }
      return;
    }

    if (selectedFile.content) {
      contentCacheRef.current.set(selectedFile.name, selectedFile.content);
      serverBaselineRef.current.set(selectedFile.name, selectedFile.content);
      if (editorRef.current && editorRef.current.getValue() !== selectedFile.content) {
        editorRef.current.setValue(selectedFile.content);
      }
      return;
    }

    let cancelled = false;
    setLoadingFiles((prev) => new Set(prev).add(selectedFile.name));
    if (workspaceId) {
      workflowService.getFileContent(workspaceId, selectedFile.name)
        .then((content) => {
          if (!cancelled) {
            contentCacheRef.current.set(selectedFile.name, content);
            serverBaselineRef.current.set(selectedFile.name, content);
            if (editorRef.current && editorRef.current.getValue() !== content) {
              editorRef.current.setValue(content);
            }
          }
        })
        .catch((err) => {
          console.error(`[Monaco] Failed to load ${selectedFile.name}:`, err);
        })
        .finally(() => {
          if (!cancelled) {
            setLoadingFiles((prev) => {
              const next = new Set(prev);
              next.delete(selectedFile.name);
              return next;
            });
          }
        });
    }
    return () => { cancelled = true; };
  }, [selectedFile, workspaceId]);

  // T7: live offline flag for the memoised save path — the editor mount
  // callback captures flushSave ONCE, so reading state directly would go
  // stale the moment connectivity flips.
  const isOfflineRef = useRef(isOffline);
  isOfflineRef.current = isOffline;

  // T7: THE single save path — debounced auto-save, Cmd/Ctrl+S and the
  // error-banner Retry button all funnel through here.
  const flushSave = useCallback(async () => {
    if (!selectedFile || !editorRef.current) return;
    const content = editorRef.current.getValue();
    const fileName = selectedFile.name;

    // An explicit flush supersedes any pending debounced auto-save (exactly-once).
    if (debounceTimerRef.current) {
      clearTimeout(debounceTimerRef.current);
      debounceTimerRef.current = null;
    }

    setSaveStates(prev => ({ ...prev, [fileName]: 'saving' }));

    try {
      if (isOfflineRef.current) {
        localStorage.setItem(`iacgenie_offline:${fileName}`, content);
      } else if (workspaceId) {
        const token = localStorage.getItem('iacgenie_token');
        const res = await fetch('/api/code/save', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(token ? { 'Authorization': `Bearer ${token}` } : {})
          },
          body: JSON.stringify({
            workspace_id: workspaceId,
            filepath: fileName,
            content: content
          })
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        serverBaselineRef.current.set(fileName, content);
      }

      setSaveStates(prev => ({ ...prev, [fileName]: 'saved' }));
      setTimeout(() => {
        setSaveStates(prev => {
          const next = { ...prev };
          if (next[fileName] === 'saved') delete next[fileName];
          return next;
        });
      }, 1500);

      if (onCodeChange) onCodeChange(content);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      console.warn('[T7] auto-save failed for', fileName, message);
      // Surfaced via the save-error banner (no console.error noise).
      setSaveStates(prev => ({ ...prev, [fileName]: 'error' }));
    }
  }, [selectedFile, workspaceId, onCodeChange]);

  const handleEditorDidMount = useCallback(
    (editor: monaco.editor.IStandaloneCodeEditor) => {
      editorRef.current = editor;

      // VFY-1.4: paint the markers we already know about — this callback is
      // memoised, so it reaches the painter and the live problem list through
      // refs instead of capturing bindings declared further down.
      applyMarkersRef.current(problemsRef.current, selectedFileRef.current?.name ?? null);
      // T8: paint the line tints we already know about (same feed as markers).
      applyTintingsRef.current(problemsRef.current, selectedFileRef.current?.name ?? null);

      // T7: explicit save shortcut — editor-scoped AND window-level (Mac
      // semantics; works even when focus leaves the Monaco widget).
      editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, () => {
        void flushSave();
      });
      const handleKeyDown = (e: KeyboardEvent) => {
        if ((e.metaKey || e.ctrlKey) && e.key === 's') {
          e.preventDefault();
          void flushSave();
        }
      };
      window.addEventListener('keydown', handleKeyDown);
      editor.onDidDispose?.(() => window.removeEventListener('keydown', handleKeyDown));

      editor.onDidChangeModelContent(() => {
        if (!selectedFile) return;

        // T7: mark file unsaved (tri-state save model)
        setSaveStates((prev) => ({ ...prev, [selectedFile.name]: 'unsaved' }));

        // Debounced auto-save through the SAME flush path as Cmd+S.
        if (debounceTimerRef.current) {
          clearTimeout(debounceTimerRef.current);
        }
        debounceTimerRef.current = setTimeout(() => {
          void flushSave();
        }, 2000); // 2-second debounce
      });
    },
    [flushSave, selectedFile]
  );

  // Debounce cleanup
  useEffect(() => {
    return () => {
      if (debounceTimerRef.current) {
        clearTimeout(debounceTimerRef.current);
      }
    };
  }, []);

  // Snapshot of the buffers we actually KNOW: cached/lazy-loaded content plus the
  // live editor value. Never hand the backend a blank body for a file we never loaded.
  const collectKnownFiles = useCallback((): Array<{ path: string; content: string }> => {
    const out: Array<{ path: string; content: string }> = [];
    const seen = new Set<string>();
    for (const f of files) {
      const cached = contentCacheRef.current.get(f.name);
      if (cached !== undefined) { out.push({ path: f.name, content: cached }); seen.add(f.name); }
      else if (typeof f.content === 'string' && f.content.length > 0) { out.push({ path: f.name, content: f.content }); seen.add(f.name); }
    }
    if (selectedFile && editorRef.current) {
      const v = editorRef.current.getValue(); // live editor truth, even if '' (user emptied the file)
      const i = out.findIndex((e) => e.path === selectedFile.name);
      if (i >= 0) out[i] = { path: selectedFile.name, content: v };
      else if (!seen.has(selectedFile.name)) out.push({ path: selectedFile.name, content: v });
    }
    return out;
  }, [files, selectedFile]);

  // --- VFY-2.3: real plan preview + approval gate ---------------------------
  // Declared ahead of the stages hook because the Apply gate consumes the
  // approval state derived here (GET /api/tofu/<sid>/plan).
  const [planResp, setPlanResp] = useState<TofuPlanResponse | null>(null);
  const [planStatus, setPlanStatus] = useState<'idle' | 'loading' | 'loaded' | 'none' | 'error'>('idle');
  const [, setPlanError] = useState<string | null>(null);
  /** VFY-3.4: gates DISCRETE apply-chip clicks behind the Floci confirmation dialog. */
  const [confirmApplyOpen, setConfirmApplyOpen] = useState(false);
  const planStageSeenRef = useRef(false);

  // GT-3 §4 — one visible, server-phrased cue for the statuses a user can act on
  // (403 forbidden / 404 vanished / 409 human gate). `stage` is only carried when
  // the notice came from a stage failure, which is what unlocks the apply advice.
  const [sessionNotice, setSessionNotice] = useState<{
    status: number;
    message: string;
    stage?: string;
  } | null>(null);
  /** Last stage-plus-message we turned into a notice — repeated renders must not spam. */
  const noticedStageFailuresRef = useRef<Map<string, string>>(new Map());

  const planApproval = useMemo<PlanApprovalState | null>(() => {
    if (planStatus === 'loaded') {
      return { hasPlan: Boolean(planResp?.plan), approved: planResp?.approved === true };
    }
    if (planStatus === 'none') {
      return { hasPlan: false, approved: false };
    }
    // idle / loading / error: approval unknown — keep the legacy gate so a
    // transient plan-read failure never spuriously locks Apply (the server's
    // own 409 remains the ultimate arbiter).
    return null;
  }, [planStatus, planResp]);

  // T2/T5: tool-aware stage runs. useTofuStages remains the executor for the
  // tofu track internally (useStageRuns delegates); CM tracks execute LIVE via
  // POST /api/tofu/{sid}/cm/{stage} (useCmStages transport), with honest
  // locked/unavailable states for catalog-unavailable stages (chef `test`).
  const stageRuns = useStageRuns({
    sessionId: workspaceId ?? null,
    cmTool,
    projectId,
    getFiles: collectKnownFiles,
    onLog: onAddLog ? (entry) => onAddLog(entry) : undefined,
    planApproval,
  });
  const tofu = stageRuns.tofu;

  // T2: one horizontal track per active tool (infra always + elected CM tool).
  const stageTracks = useMemo(
    () =>
      resolvePipeline(cmTool).map(({ tool, stages }) => ({
        tool,
        title: TRACK_TITLES[tool].title,
        subtitle: TRACK_TITLES[tool].subtitle,
        stages,
      })),
    [cmTool]
  );
  // Which requiresApproval node the confirm modal was opened for (defaults to tofu apply).
  const pendingApprovalNodeRef = useRef<{ tool: ToolId; stageId: string } | null>(null);

  // T6: CM confirmation gate (ansible dry-run/real-run, chef/puppet single
  // confirm). Target carries the elected CM tool + the requiresApproval stage.
  const [cmConfirmOpen, setCmConfirmOpen] = useState(false);
  const [cmConfirmTarget, setCmConfirmTarget] = useState<{ tool: ToolId; stageId: string } | null>(null);

  // T8(c) — Runbar seam: prop-driven stage execution. R4 verification: stage
  // execution is hook-internal — stage chips call stageRuns.runStage(tool, id),
  // with requiresApproval nodes routed through the confirm modals. This minimal
  // prop-driven bridge replays THAT SAME path when runStageRequest.nonce changes.
  const lastRunStageNonceRef = useRef<number | null>(null);
  useEffect(() => {
    if (!runStageRequest) return;
    if (lastRunStageNonceRef.current === runStageRequest.nonce) return;
    lastRunStageNonceRef.current = runStageRequest.nonce;
    const { stageId, tool: qualifiedTool } = runStageRequest;
    // Tool-qualified requests search the named tool's track FIRST; the legacy
    // first-match order is preserved for unqualified/unknown-tool requests.
    const orderedTracks = qualifiedTool
      ? [
          ...stageTracks.filter((track) => track.tool === qualifiedTool),
          ...stageTracks.filter((track) => track.tool !== qualifiedTool),
        ]
      : stageTracks;
    for (const { tool, stages } of orderedTracks) {
      const def = stages.find((stage) => stage.id === stageId);
      if (!def) continue;
      if (def.requiresApproval) {
        // Same confirmation gate the discrete chips use.
        if (tool !== 'opentofu') {
          setCmConfirmTarget({ tool, stageId });
          setCmConfirmOpen(true);
        } else {
          pendingApprovalNodeRef.current = { tool, stageId };
          setConfirmApplyOpen(true);
        }
        return;
      }
      void stageRuns.runStage(tool, stageId);
      return;
    }
    // Unknown stage id for the active tracks — honest no-op, logged for operators.
    onAddLog?.({
      stage: 'run_stage_request',
      status: 'error',
      message: `Unknown stage "${stageId}" for the active pipeline tracks.`,
    });
  }, [runStageRequest, stageTracks, stageRuns.runStage, onAddLog]);


  /** (Re)read the reviewable plan for the connected session. `force` regenerates
   *  the CM dry-run preview server-side (P2.2 composite Re-run affordance). */
  const loadPlan = useCallback(async (force = false): Promise<void> => {
    const sid = workspaceId;
    if (!sid) {
      setPlanResp(null);
      setPlanStatus('idle');
      setPlanError(null);
      return;
    }
    setPlanStatus('loading');
    setPlanError(null);
    try {
      const resp = await getTofuPlan(sid, force ? { force: true } : undefined);
      setPlanResp(resp);
      setPlanStatus(resp.plan ? 'loaded' : 'none');
    } catch (err) {
      if (err instanceof TofuPlanError && err.status === 404) {
        // Honest "no plan yet" — not an error worth alarming on.
        setPlanResp(null);
        setPlanStatus('none');
        setPlanError(null);
      } else {
        const message = err instanceof Error ? err.message : String(err);
        if (err instanceof TofuPlanError && err.status === 403) {
          // Someone else's session (or a revoked grant): say so in words the
          // server gave us, next to the drawer's own error state.
          setSessionNotice({ status: 403, message });
        }
        setPlanStatus('error');
        setPlanError(message);
      }
    }
  }, [workspaceId]);

  // Fresh session -> reset the drawer + fetch its plan.
  useEffect(() => {
    planStageSeenRef.current = false;
    noticedStageFailuresRef.current = new Map();
    setSessionNotice(null);
    void loadPlan();
  }, [loadPlan]);

  // A freshly recorded plan (new sha256) invalidates any prior approval, so
  // re-read the gate the moment the Plan stage flips to success.
  useEffect(() => {
    const planStage = tofu.stages.find((stage) => stage.id === 'plan');
    if (planStage?.status === 'success') {
      if (!planStageSeenRef.current) {
        planStageSeenRef.current = true;
        void loadPlan();
      }
    } else {
      planStageSeenRef.current = false;
    }
  }, [tofu.stages, loadPlan]);

  // GT-3 §4 — a stage flipping to `failed` with a transport-shaped errorLog owes the
  // user a visible cue phrased from server fields. Same discipline as the watchers
  // above: terminal observations only, de-duplicated per stage + message so repeat
  // renders cannot spam the banner. Nothing here retries anything.
  useEffect(() => {
    for (const stage of tofu.stages) {
      if (stage.status !== 'failed' || !stage.errorLog) continue;
      const classified = classifyTofuHttpFailure(stage.errorLog);
      const status = classified.status;
      if (status === null || !SESSION_NOTICE_STATUSES.includes(status)) continue;

      const stamp = `${stage.id}|${stage.errorLog}`;
      if (noticedStageFailuresRef.current.get(stage.id) === stamp) continue;
      noticedStageFailuresRef.current.set(stage.id, stamp);
      setSessionNotice({ status, message: stage.errorLog, stage: stage.id });

      // 409 on Apply is the human gate refusing: quote the server reason loudly AND
      // re-read the drawer so the approval pill tells the truth.
      if (stage.id === 'apply' && status === 409) {
        toast.error(classified.detail || stage.errorLog);
        void loadPlan();
      }
    }
  }, [tofu.stages, loadPlan]);

  // =========================================================================
  // VFY-1.4 — diagnostics → Monaco markers, Problems pane, repair orchestration
  // =========================================================================

  // --- (a) Problems model -------------------------------------------------
  const problems: NormalizedProblem[] = useMemo(() => {
    const merged: Omit<NormalizedProblem, 'id'>[] = [];

    // T3: field-for-field identical to the previous inline mapping — the
    // opentofuAdapter owns the severity/message/file/line/column/snippet guards
    // (incl. the MISSING_MESSAGE_PLACEHOLDER fallback); the mapper adds ids and
    // fileScope before the shared dedupe below.
    merged.push(...toolDiagnosticsToProblems(opentofuAdapter(tofu.diagnostics).diagnostics));

    for (const issue of validationIssues || []) {
      merged.push({
        severity: toProblemSeverity(issue.severity),
        message: issue.message,
        file: selectedFile?.name ?? null,
        line: typeof issue.line === 'number' ? issue.line : null,
        column: typeof issue.column === 'number' ? issue.column : null,
        source: 'validator',
      });
    }

    // P2b: security findings join the same pane (deduped below like everything
    // else). File-scope findings are listed here but never squiggled — see
    // applyMarkers/markerEligibleProblems.
    merged.push(...securityFindingsToProblems(tofu.securityOutcome?.findings ?? []));

    // F5: CM lint advisories join the same pane (deduped below like everything
    // else). The mapper forces severity 'info' + '<tool>-lint' source (Lint
    // group, zero fix affordances) and fileScope=true (listed, never squiggled).
    merged.push(...cmAdvisoriesToProblems(cmAdvisories));

    // Same file/line/message arriving from both sources is one problem, not two.
    const seen = new Set<string>();
    const deduped: NormalizedProblem[] = [];
    merged.forEach((candidate) => {
      const key = `${candidate.file ?? ''}|${candidate.line ?? ''}|${candidate.message}`;
      if (seen.has(key)) return;
      seen.add(key);
      deduped.push({ ...candidate, id: `prob-${deduped.length}` });
    });
    return deduped;
  }, [tofu.diagnostics, tofu.securityOutcome, validationIssues, selectedFile, cmAdvisories]);

  problemsRef.current = problems;

  // P2c: raw security findings mirror + a lookup keyed EXACTLY like the problems
  // dedupe (`file|line|message`) so a clicked NormalizedProblem resolves back to
  // its RAW finding (scanner/check_id/raw severity preserved).
  const securityFindingsRef = useRef<SecurityFinding[]>([]);
  securityFindingsRef.current = tofu.securityOutcome?.findings ?? [];
  const rawFindingByKey = useMemo(() => {
    const map = new Map<string, SecurityFinding>();
    for (const finding of tofu.securityOutcome?.findings ?? []) {
      if (!finding || typeof finding !== 'object') continue;
      map.set(`${finding.file ?? ''}|${finding.line ?? ''}|${finding.message}`, finding);
    }
    return map;
  }, [tofu.securityOutcome]);

  /** Resolve a pane problem back to the raw finding; chip-parsing is the fallback. */
  const resolveRawFinding = useCallback(
    (problem: NormalizedProblem): SecurityFinding => {
      const key = `${problem.file ?? ''}|${problem.line ?? ''}|${problem.message}`;
      const hit = rawFindingByKey.get(key);
      if (hit) return hit;
      const [scannerPart = '', checkPart = ''] = (problem.source ?? '').split(' \u00b7 ');
      const severityFallback =
        problem.severity === 'error' ? 'HIGH' : problem.severity === 'info' ? 'LOW' : 'MEDIUM';
      return {
        scanner: scannerPart.trim() || 'security',
        check_id: checkPart.trim(),
        severity: severityFallback,
        file: problem.file ?? null,
        line: problem.line ?? null,
        message: problem.message,
      };
    },
    [rawFindingByKey]
  );

  // --- (b) Monaco markers --------------------------------------------------
  // T6: `originVersionId` threads the model version a batch was computed
  // against. The synchronous problems-prop path passes none (always fresh);
  // any future ASYNC producer must capture
  // `editorRef.current?.getModel()?.getVersionId()` when its request starts
  // and thread it through — late results against a superseded version are
  // dropped instead of squiggling positions that no longer exist. Owner stays
  // MARKER_OWNER ('iacgenie-diagnostics').
  const applyMarkers = useCallback(
    (list: NormalizedProblem[], fileName: string | null, originVersionId?: number) => {
      const model = editorRef.current?.getModel();
      if (!model) return;
      if (shouldDropStaleMarkers(model.getVersionId(), originVersionId)) return;
      const byFile = diagnosticsToFileMarkers(markerEligibleProblems(list));
      const key = pickMarkerKey(byFile, fileName);
      monaco.editor.setModelMarkers(model, MARKER_OWNER, key ? byFile.get(key) || [] : []);
    },
    []
  );

  applyMarkersRef.current = applyMarkers;

  useEffect(() => {
    applyMarkers(problems, selectedFile?.name ?? null);
  }, [applyMarkers, problems, selectedFile]);

  // --- (b2) Line tinting (T8) --------------------------------------------------
  // Same single diagnostics source as the gutter markers: markerEligibleProblems
  // → diagnosticsToFileMarkers → pickMarkerKey. Error/warning lines of the CURRENT
  // file get whole-line decorations (--theme-err-bg / --theme-warn-bg semantics via
  // the class rules injected next to the root). The collection is recreated when
  // the editor identity changes (diff-mode remount) and refreshed whenever the
  // problems or the open file change. No second diagnostics source.
  const applyLineTinting = useCallback((list: NormalizedProblem[], fileName: string | null) => {
    const editor = editorRef.current;
    if (!editor) return;
    // Defensive: hosts whose editor stubs predate the decorations-collection API
    // simply get no tinting (gutter markers are unaffected).
    if (typeof editor.createDecorationsCollection !== 'function') return;
    if (tintOwnerRef.current !== editor || !tintCollectionRef.current) {
      tintOwnerRef.current = editor;
      tintCollectionRef.current = editor.createDecorationsCollection();
    }
    const byFile = diagnosticsToFileMarkers(markerEligibleProblems(list));
    const key = pickMarkerKey(byFile, fileName);
    const markers = key ? byFile.get(key) || [] : [];
    // Worst severity per line wins (Error 8 beats Warning 4).
    const severityByLine = new Map<number, number>();
    for (const marker of markers) {
      const line = marker.startLineNumber;
      const previous = severityByLine.get(line);
      if (previous === undefined || marker.severity > previous) {
        severityByLine.set(line, marker.severity);
      }
    }
    const decorations: monaco.editor.IModelDeltaDecoration[] = [];
    severityByLine.forEach((severity, line) => {
      // monaco.MarkerSeverity literals mirror diagnosticsMarkers.ts (Warning 4, Error 8).
      const className =
        severity >= 8
          ? 'iacgenie-line-tint-error'
          : severity >= 4
            ? 'iacgenie-line-tint-warning'
            : null;
      if (!className) return;
      decorations.push({
        range: { startLineNumber: line, startColumn: 1, endLineNumber: line, endColumn: 1000000 },
        options: { isWholeLine: true, className },
      });
    });
    tintCollectionRef.current.set(decorations);
  }, []);

  applyTintingsRef.current = applyLineTinting;

  useEffect(() => {
    applyLineTinting(problems, selectedFile?.name ?? null);
  }, [applyLineTinting, problems, selectedFile]);

  useEffect(
    () => () => {
      const model = editorRef.current?.getModel();
      if (model) monaco.editor.setModelMarkers(model, MARKER_OWNER, []);
    },
    []
  );

  // --- (c) Problems jump plumbing ------------------------------------------
  // T10: the Problems PANE moved to the host shell; the panel keeps only the
  // jump-to-line stash shared with revealTarget.
  const pendingJumpRef = useRef<{ file: string; line: number | null; column: number | null } | null>(null);

  // --- Pipeline run-edge toasts ---------------------------------------------
  // T10: the dock/ribbon these edges used to pulse now live in the host shell;
  // the panel keeps the honest one-shot toasts on noteworthy edges (idle→running,
  // running→failed) tracked via a ref of the previous snapshot.
  const dockPrevRef = useRef({ isExecuting: false, hasFailed: false, planReady: false });

  useEffect(() => {
    const prev = dockPrevRef.current;
    const isExecuting = stageRuns.isExecuting;
    const hasFailed = stageTracks.some((track) =>
      (stageRuns.tracks[track.tool]?.stages ?? []).some((s) => s.status === 'failed'),
    );
    const planReady = planStatus === 'loaded';
    if (isExecuting && !prev.isExecuting) {
      toast('Pipeline running \u2026', { icon: '\u2699\ufe0f' });
    } else if (hasFailed && !prev.hasFailed) {
      toast('Pipeline stage failed \u2014 see Logs.', { icon: '\u274c' });
    }
    dockPrevRef.current = { isExecuting, hasFailed, planReady };
  }, [stageRuns.isExecuting, stageRuns.tracks, planStatus, stageTracks]);

  // T3: stale squiggles die the moment a re-run STARTS (rising edge only —
  // between runs the server truth owns the markers via the problems effect
  // above, which repaints on completion).
  const execEdgePrevRef = useRef(false);
  useEffect(() => {
    const isExecuting = stageRuns.isExecuting;
    if (isExecuting && !execEdgePrevRef.current) {
      applyMarkers([], selectedFile?.name ?? null);
    }
    execEdgePrevRef.current = isExecuting;
  }, [stageRuns.isExecuting, applyMarkers, selectedFile]);

  /** Clamp to the model's real geometry, then park the caret and scroll. */
  const revealPosition = useCallback((lineValue: number | null, columnValue: number | null) => {
    const editor = editorRef.current;
    const model = editor?.getModel();
    if (!editor || !model) return;
    const lineCount = Math.max(1, model.getLineCount());
    const rawLine = typeof lineValue === 'number' && Number.isFinite(lineValue) ? Math.floor(lineValue) : 1;
    const line = Math.min(Math.max(1, rawLine), lineCount);
    const rawColumn =
      typeof columnValue === 'number' && Number.isFinite(columnValue) ? Math.floor(columnValue) : 1;
    const maxColumn = Math.max(1, model.getLineMaxColumn(line));
    const column = Math.min(Math.max(1, rawColumn), maxColumn);
    editor.setPosition({ lineNumber: line, column });
    editor.revealLineInCenter(line);
    editor.focus();
  }, []);

  const jumpToProblem = useCallback(
    (problem: NormalizedProblem) => {
      const target = typeof problem.file === 'string' ? problem.file.trim() : '';
      const currentName = selectedFileRef.current?.name ?? null;
      if (!target || target === currentName) {
        revealPosition(problem.line ?? null, problem.column ?? null);
        return;
      }
      const known = files.find((file) => file.name === target) || null;
      // Not in the tree yet: ask the parent for a buffer we can lazily hydrate.
      const targetFile: GeneratedFile = known || { name: target, language: 'hcl', content: '' };
      pendingJumpRef.current = {
        file: target,
        line: typeof problem.line === 'number' ? problem.line : null,
        column: typeof problem.column === 'number' ? problem.column : null,
      };
      onFileSelect(targetFile);
    },
    [files, onFileSelect, revealPosition]
  );

  // The stash is released only once the newly selected file is on screen.
  useEffect(() => {
    const pending = pendingJumpRef.current;
    if (!pending || !selectedFile) return;
    if (pending.file !== selectedFile.name) return;
    pendingJumpRef.current = null;
    const frame = requestAnimationFrame(() => {
      revealPosition(pending.line, pending.column);
    });
    return () => cancelAnimationFrame(frame);
  }, [selectedFile, revealPosition]);

  // --- T8(b) — external reveal seam -----------------------------------------
  // Security/Problems go-to-line: on every revealTarget.nonce change, reveal +
  // focus the named model at the requested line. Cross-file requests ride the
  // SAME pending-jump stash as ProblemsPane jumps (buffer hydrates first, then
  // the effect above reveals); same-file requests revealRangeInCenter + focus.
  const lastRevealNonceRef = useRef<number | null>(null);
  useEffect(() => {
    if (!revealTarget) return;
    if (lastRevealNonceRef.current === revealTarget.nonce) return;
    lastRevealNonceRef.current = revealTarget.nonce;
    const target = typeof revealTarget.file === 'string' ? revealTarget.file.trim() : '';
    const currentName = selectedFileRef.current?.name ?? null;
    if (target && target !== currentName) {
      const known = files.find((file) => file.name === target) || null;
      pendingJumpRef.current = {
        file: target,
        line: Number.isFinite(revealTarget.line) ? Math.floor(revealTarget.line) : null,
        column: null,
      };
      onFileSelect(known || { name: target, language: 'hcl', content: '' });
      return;
    }
    const editor = editorRef.current;
    const model = editor?.getModel();
    if (!editor || !model) return;
    const lineCount = Math.max(1, model.getLineCount());
    const rawLine = Number.isFinite(revealTarget.line) ? Math.floor(revealTarget.line) : 1;
    const line = Math.min(Math.max(1, rawLine), lineCount);
    const maxColumn = Math.max(1, model.getLineMaxColumn(line));
    editor.setPosition({ lineNumber: line, column: 1 });
    editor.revealRangeInCenter({
      startLineNumber: line,
      startColumn: 1,
      endLineNumber: line,
      endColumn: maxColumn,
    });
    editor.focus();
  }, [revealTarget, files, onFileSelect]);

  // --- (e) Repair diff orchestration --------------------------------------
  const [repairsOpen, setRepairsOpen] = useState(false);
  const [repairMeta, setRepairMeta] = useState<RepairAttemptMeta | null>(null);
  const [repairDiffs, setRepairDiffs] = useState<RepairFileDiff[] | null>(null);
  const [repairHistory, setRepairHistory] = useState<RepairHistoryRow[]>([]);
  const [repairBusy, setRepairBusy] = useState<'revert' | 'retry' | null>(null);
  const probingRef = useRef(false);
  const prevStageStatusRef = useRef<Map<string, string>>(new Map());

  const appendLog = useCallback(
    (status: 'success' | 'error' | 'info', message: string) => {
      if (!onAddLog) return;
      onAddLog({ stage: 'tofu_repairs', status, message });
    },
    [onAddLog]
  );

  /** Replay retained snapshots (newest first) until one explains the edits. */
  const probeRepairDiff = useCallback(
    async (stageHint?: string): Promise<void> => {
      const sid = workspaceId;
      if (!sid || probingRef.current) return;
      probingRef.current = true;
      setRepairsOpen(true);
      setRepairDiffs(null); // null == loading; never show a stale diff as fresh
      setRepairBusy(null);
      if (stageHint) {
        console.debug(`[tofu] probing repair diffs after ${stageHint} recovered`);
      }
      try {
        const status = await getTofuStatus(sid);
        setRepairHistory(status.runs || []);

        const snapshots = (status.snapshots || []).slice(0, SNAPSHOT_PROBE_LIMIT);
        const known = collectKnownFiles();
        const knownContents = new Map(known.map((entry) => [entry.path, entry.content]));

        for (const snapshot of snapshots) {
          if (!snapshot || typeof snapshot.name !== 'string' || !snapshot.name) continue;
          try {
            const snapshotFiles = await getSnapshotFiles(sid, snapshot.name);
            const afterEntries: Array<{ path: string; content: string }> = [];
            for (const snapshotFile of snapshotFiles.files) {
              if (!snapshotFile || typeof snapshotFile.path !== 'string') continue;
              try {
                // SERVER TRUTH first: an autonomous/self-healing repair rewrites
                // files on the server while editor buffers stay stale, so the
                // sandbox is the honest "after". Editor content is only a
                // fallback when the sandbox read fails for another reason.
                const fresh = await readTofuFile(sid, snapshotFile.path);
                afterEntries.push({ path: snapshotFile.path, content: fresh });
              } catch (err) {
                const message = err instanceof Error ? err.message : String(err);
                if (/not found/i.test(message)) {
                  // Deleted by the repair: an empty body IS the truth here.
                  afterEntries.push({ path: snapshotFile.path, content: '' });
                } else if (knownContents.has(snapshotFile.path)) {
                  afterEntries.push({ path: snapshotFile.path, content: knownContents.get(snapshotFile.path) || '' });
                } else {
                  console.warn(`[tofu] snapshot path ${snapshotFile.path} unreadable — excluded from the diff`);
                }
              }
            }

            const diffs = computeFileDiffs(snapshotFiles.files, afterEntries);
            if (diffs.length > 0) {
              setRepairMeta({
                snapshotName: snapshot.name,
                stage: snapshot.stage,
                attempt: snapshot.attempt,
                createdAt: snapshot.created_at,
              });
              setRepairDiffs(diffs);
              return; // first snapshot that explains the repair wins
            }
          } catch (err) {
            console.warn('[tofu] snapshot probe failed:', err);
          }
        }

        // Probed honestly and found nothing: say so instead of inventing a diff.
        const newest = snapshots[0];
        setRepairMeta(
          newest && newest.name
            ? {
                snapshotName: newest.name,
                stage: newest.stage,
                attempt: newest.attempt,
                createdAt: newest.created_at,
              }
            : null
        );
        setRepairDiffs([]);
      } catch (err) {
        console.warn('[tofu] repair probe failed:', err);
        setRepairMeta(null);
        setRepairDiffs([]);
      } finally {
        probingRef.current = false;
      }
    },
    [collectKnownFiles, workspaceId]
  );

  // A stage recovering from failure is exactly when the repair deserves review.
  useEffect(() => {
    const seen = prevStageStatusRef.current;
    for (const stage of tofu.stages) {
      const previous = seen.get(stage.id);
      // Only TERMINAL observations may overwrite the memory: 'running' is
      // transient and 'idle' is what downstream-invalidation/cancel paint —
      // letting either erase a remembered 'failed' would make the
      // failed -> success recovery undetectable on a full pipeline re-run.
      if (stage.status === 'running' || stage.status === 'idle') continue;
      seen.set(stage.id, stage.status);
      if (previous === 'failed' && stage.status === 'success') {
        void probeRepairDiff(stage.id);
      }
    }
  }, [tofu.stages, probeRepairDiff]);

  const handleRepairAccept = useCallback(() => {
    setRepairsOpen(false);
    appendLog('info', 'Repair accepted — edited files kept.');
  }, [appendLog]);

  const handleRepairRevert = useCallback(async () => {
    const sid = workspaceId;
    const snapshotName = repairMeta?.snapshotName;
    if (!sid || !snapshotName) return;
    setRepairBusy('revert');
    try {
      const reverted = await revertSnapshot(sid, snapshotName);
      for (const path of reverted.files) {
        contentCacheRef.current.delete(path);
        try {
          const fresh = await readTofuFile(sid, path);
          contentCacheRef.current.set(path, fresh);
          if (selectedFileRef.current?.name === path) {
            editorRef.current?.setValue(fresh);
          }
        } catch (err) {
          console.warn(`[tofu] could not reload ${path} after revert:`, err);
        }
      }
      appendLog(
        'success',
        `Reverted to snapshot ${snapshotName} (${reverted.restored} file(s) restored).`
      );
      await probeRepairDiff();
    } catch (err) {
      const reason = err instanceof Error ? err.message : String(err);
      appendLog('error', `Revert failed: ${reason}`);
    } finally {
      setRepairBusy(null);
    }
  }, [appendLog, probeRepairDiff, repairMeta, workspaceId]);

  const handleRepairRetry = useCallback(async () => {
    const backendStage = repairMeta?.stage;
    if (!backendStage) return;
    const uiStage = RETRYABLE_STAGES[backendStage];
    if (!uiStage) {
      appendLog('error', `Cannot retry: "${backendStage}" is not a runnable OpenTofu stage.`);
      return;
    }
    setRepairBusy('retry');
    try {
      const ok = await tofu.runStage(uiStage);
      appendLog(
        ok ? 'success' : 'error',
        ok ? `Retried tofu ${backendStage} — succeeded.` : `Retried tofu ${backendStage} — still failing.`
      );
      if (ok) setRepairsOpen(false);
    } finally {
      setRepairBusy(null);
    }
  }, [appendLog, repairMeta, tofu]);

  // =========================================================================
  // P2c — "Fix with AI" for security findings (guarded remediation loop)
  // =========================================================================
  const [securityFix, setSecurityFix] = useState<{
    phase: 'idle' | 'commissioning' | 'polling' | 'ready' | 'error';
    proposal: RemediationProposal | null;
    error: string | null;
  }>({ phase: 'idle', proposal: null, error: null });
  const [securityModalOpen, setSecurityModalOpen] = useState(false);
  /** Ref guard: commissioning/polling ignores double-clicks while busy. */
  const securityBusyRef = useRef(false);

  const clearSecurityFix = useCallback(() => {
    setSecurityFix({ phase: 'idle', proposal: null, error: null });
    setSecurityModalOpen(false);
  }, []);

  /** Poll GET proposal until diffs land or the draft refuses (immediate first poll). */
  const pollSecurityProposal = useCallback(
    async (id: string): Promise<void> => {
      const MAX_ATTEMPTS = 12;
      for (let attempt = 0; attempt < MAX_ATTEMPTS; attempt += 1) {
        if (attempt > 0) {
          await new Promise((resolve) => setTimeout(resolve, 2500));
        }
        const p = await getProposal(id);
        const draftError = typeof p.draft_error === 'string' ? p.draft_error.trim() : '';
        if (draftError) {
          const humanized = /suppression_violation/.test(draftError)
            ? `AI refused to draft: the proposed change tries to suppress findings instead of fixing them (${draftError}).`
            : `Security fix draft failed: ${draftError}`;
          setSecurityFix({ phase: 'error', proposal: null, error: humanized });
          appendLog('error', humanized);
          return;
        }
        if (Array.isArray(p.diff_files) && p.diff_files.length > 0) {
          setSecurityFix({ phase: 'ready', proposal: p, error: null });
          setSecurityModalOpen(true);
          appendLog('info', `Security fix proposal ${p.id} ready \u2014 review it.`);
          return;
        }
        // Still drafting (title/summary/diff NULL) — keep polling.
      }
      const exhausted = 'Security fix draft is still generating \u2014 try again in a moment.';
      setSecurityFix({ phase: 'error', proposal: null, error: exhausted });
      appendLog('error', exhausted);
    },
    [appendLog]
  );

  const handleFixSecurityProblems = useCallback(
    async (problems: NormalizedProblem[], _label: string): Promise<void> => {
      if (securityBusyRef.current) return;
      if (!projectId) {
        const message = 'No project selected \u2014 pick a project before commissioning a fix.';
        setSecurityFix({ phase: 'error', proposal: null, error: message });
        appendLog('error', message);
        return;
      }
      const findings = problems.map((problem) => resolveRawFinding(problem));
      // Files we KNOW: known buffers first, then any finding file the cache holds.
      const fileMap = new Map<string, string>();
      for (const entry of collectKnownFiles()) fileMap.set(entry.path, entry.content);
      const missing: string[] = [];
      for (const finding of findings) {
        const path = typeof finding.file === 'string' ? finding.file.trim() : '';
        if (!path || fileMap.has(path)) continue;
        const cached = contentCacheRef.current.get(path);
        if (cached !== undefined) fileMap.set(path, cached);
        else missing.push(path);
      }
      if (missing.length > 0) {
        const message = `Cannot commission security fix \u2014 file(s) not loaded: ${missing.join(', ')}.`;
        setSecurityFix({ phase: 'error', proposal: null, error: message });
        appendLog('error', message);
        return;
      }
      const files = Array.from(fileMap, ([path, content]) => ({ path, content }));
      securityBusyRef.current = true;
      setSecurityFix({ phase: 'commissioning', proposal: null, error: null });
      try {
        const created = await createSecurityFixProposal({
          project_id: projectId,
          source_session_id: workspaceId ?? null,
          findings,
          files,
        });
        setSecurityFix({ phase: 'polling', proposal: null, error: null });
        await pollSecurityProposal(created.id);
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        setSecurityFix({ phase: 'error', proposal: null, error: message });
        appendLog('error', `Security fix proposal failed: ${message}`);
      } finally {
        securityBusyRef.current = false;
      }
    },
    [appendLog, collectKnownFiles, pollSecurityProposal, projectId, resolveRawFinding, workspaceId]
  );

  /** ACCEPT: write every diff back into the buffers, flush via the SAME save
   *  endpoint as auto-save, then re-run the security stage. */
  const handleSecurityFixAccept = useCallback(async (): Promise<void> => {
    const proposal = securityFix.proposal;
    setSecurityModalOpen(false);
    if (!proposal) return;
    const diffs = Array.isArray(proposal.diff_files) ? proposal.diff_files : [];
    for (const diff of diffs) {
      const path = diff.path;
      const after = typeof diff.after === 'string' ? diff.after : '';
      contentCacheRef.current.set(path, after);
      if (selectedFileRef.current?.name === path) {
        editorRef.current?.setValue(after);
      }
      setSaveStates((prev) => ({ ...prev, [path]: 'saved' }));
      try {
        const token = localStorage.getItem('iacgenie_token');
        await fetch('/api/code/save', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
          },
          body: JSON.stringify({ workspace_id: workspaceId, filepath: path, content: after }),
        });
      } catch (err) {
        console.warn('[security-fix] explicit save failed for', path, err);
        appendLog('error', `Failed to save ${path} after applying the security fix: ${err instanceof Error ? err.message : String(err)}`);
      }
    }
    appendLog('success', `Security fix proposal ${proposal.id} applied \u2014 re-running security stage.`);
    clearSecurityFix();
    void tofu.runStage('security');
  }, [appendLog, clearSecurityFix, securityFix.proposal, tofu, workspaceId]);

  /** REJECT (explicit Reject button ONLY): buffers stay UNTOUCHED; the refusal is audited. */
  const handleSecurityFixReject = useCallback((): void => {
    const proposal = securityFix.proposal;
    appendLog('info', `Security fix proposal ${proposal?.id ?? '(unknown)'} rejected \u2014 buffer unchanged.`);
    clearSecurityFix();
  }, [appendLog, clearSecurityFix, securityFix.proposal]);

  /**
   * CLOSE (Esc/backdrop/X): DISMISS WITHOUT DECIDING \u2014 NO audit log and the
   * proposal is RETAINED (never call clearSecurityFix here; it nulls it).
   * Re-clicking Fix-with-AI recovers the loop.
   */
  const handleSecurityFixClose = useCallback((): void => {
    setSecurityModalOpen(false);
  }, []);

  // =========================================================================
  // T8 — bounded stage-fix review loop ("Fix with AI" on a failed stage chip)
  //
  // SAFETY DOCTRINE (RemediationProposalCard): AI fixes are NEVER silently
  // applied. Every mutation traces to an explicit click — only
  // handleStageFixAcceptAll writes a buffer, saves and re-runs; reject/close
  // leave every buffer untouched. Conflicted hunks abort the whole round
  // (never partial-silent). The attempt counter is client-per-(tool,stage);
  // the server re-enforces the cap via 409 STAGE_FIX_ATTEMPT_CAP_EXCEEDED.
  // =========================================================================
  interface StageFixLoopState {
    open: boolean;
    phase: 'idle' | 'requesting' | 'proposed' | 'saving' | 'rerunning' | 'passed' | 'reopened';
    tool: ToolId | null;
    stageId: string | null;
    errorLog: string;
    filePath: string | null;
    proposal: StageFixProposal | null;
    error: string | null;
    stale: boolean;
    capped: boolean;
    attempt: number;
    maxAttempts: number;
    history: Array<{ attempt: number; outcome: string }>;
  }
  const STAGE_FIX_IDLE: StageFixLoopState = {
    open: false, phase: 'idle', tool: null, stageId: null, errorLog: '', filePath: null,
    proposal: null, error: null, stale: false, capped: false, attempt: 1, maxAttempts: 3, history: [],
  };
  const [stageFix, setStageFix] = useState<StageFixLoopState>(STAGE_FIX_IDLE);
  /** One in-flight stage-fix POST at a time; superseded/unmounted requests abort. */
  const stageFixControllerRef = useRef<AbortController | null>(null);
  /** Client-side attempt counter per (tool, stage) loop — server-authoritative. */
  const stageFixAttemptRef = useRef<Map<string, number>>(new Map());
  /** Mirror of the card's local hunk selection (toggle callbacks keep it honest). */
  const stageFixSelectedRef = useRef<Set<number>>(new Set());
  /** Rail chips (AiSidePanel) — one per active (tool, stage) loop. */
  const stageFixChipsRef = useRef<StageFixProposalSummary[]>([]);

  useEffect(() => () => {
    stageFixControllerRef.current?.abort();
  }, []);

  const upsertStageFixChip = useCallback((chip: StageFixProposalSummary) => {
    if (!onStageFixProposalsChange) return;
    const key = `${chip.tool}/${chip.stage}`;
    const rest = stageFixChipsRef.current.filter((c) => `${c.tool}/${c.stage}` !== key);
    stageFixChipsRef.current = [...rest, chip];
    onStageFixProposalsChange(stageFixChipsRef.current.map((c) => ({ ...c })));
  }, [onStageFixProposalsChange]);

  // T10 — plan summary → AiSidePanel rail. Emits null when no plan is loaded.
  useEffect(() => {
    if (!onPlanSummaryChange) return;
    const summary = planResp?.plan?.resource_summary;
    onPlanSummaryChange(summary ? { add: summary.add, change: summary.change, destroy: summary.destroy, approved: planResp?.approved === true } : null);
  }, [onPlanSummaryChange, planResp?.plan?.resource_summary, planResp?.approved]);

  // T3 — runbar egress. Projects the panel's EXISTING ribbon/stage state
  // (useStageRuns tracks + the tofu security stage) into RunbarState. Purely
  // additive: with onRunbarStateChange omitted nothing runs beyond the guard.
  useEffect(() => {
    if (!onRunbarStateChange) return;
    const stageStates: RunbarState['stageStates'] = {};
    // T2 egress: per-tool disambiguated projection — computed INSIDE the same
    // loop (no new effect, no dependency-array change).
    const tracksByTool: RunbarState['tracks'] = {};
    let pendingApprovalStageId: string | null = null;
    for (const { tool, stages } of resolvePipeline(cmTool)) {
      const track = stageRuns.tracks[tool];
      const statusById: Record<string, string> = {};
      for (const stage of track.stages) statusById[stage.id] = stage.status;
      const perToolStages: Record<string, { status: string; running?: boolean }> = {};
      for (const stage of track.stages) {
        perToolStages[stage.id] = {
          status: stage.status,
          running: track.running.has(stage.id),
        };
      }
      tracksByTool[tool] = perToolStages;
      for (const stage of track.stages) {
        // First track wins on shared ids — the infra track precedes CM tracks,
        // so the always-active opentofu state is authoritative for duplicates.
        if (!(stage.id in stageStates)) {
          stageStates[stage.id] = {
            status: stage.status,
            running: track.running.has(stage.id),
          };
        }
      }
      if (pendingApprovalStageId === null) {
        for (const def of stages) {
          if (!def.requiresApproval) continue;
          const prereqsMet = def.prerequisites.every((pre) => statusById[pre] === 'success');
          const selfStatus = statusById[def.id];
          if (prereqsMet && selfStatus !== 'success' && selfStatus !== 'running') {
            pendingApprovalStageId = def.id;
            break;
          }
        }
      }
    }
    const securityStage = tofu.stages.find((stage) => stage.id === 'security');
    let scanStatus: RunbarState['scanStatus'] = 'off';
    if (securityStage) {
      if (securityStage.status === 'running') scanStatus = 'running';
      else if (securityStage.status === 'success') scanStatus = 'pass';
      else if (securityStage.status === 'failed') scanStatus = 'fail';
      else scanStatus = 'idle';
    }
    onRunbarStateChange({
      cmTool: cmTool ?? null,
      stageStates,
      scanStatus,
      pendingApprovalStageId,
      tracks: tracksByTool,
    });
  }, [onRunbarStateChange, stageRuns.tracks, tofu.stages, cmTool]);

  /** Live-truth buffer read (editor first, then cache, then prop content). */
  const stageFixContentFor = useCallback((path: string): string | null => {
    if (selectedFileRef.current?.name === path) {
      const live = editorRef.current?.getValue();
      if (typeof live === 'string') return live;
    }
    const cached = contentCacheRef.current.get(path);
    if (cached !== undefined) return cached;
    const known = files.find((file) => file.name === path);
    return known ? known.content : null;
  }, [files]);

  /** Which workspace file a stage failure names (basename scan, else selection). */
  const stageFixTargetFile = useCallback((errorLog: string): GeneratedFile | null => {
    const hit = files.find((file) => errorLog.includes(file.name));
    return hit ?? selectedFileRef.current;
  }, [files]);

  /** POST one proposal attempt (shared by the initial request and stale refresh). */
  const postStageFixAttempt = useCallback(async (params: {
    tool: ToolId;
    stageId: string;
    errorLog: string;
    filePath: string;
    attempt: number;
  }): Promise<void> => {
    const sid = workspaceId;
    if (!sid) {
      const message = 'Cannot request a stage fix \u2014 no workspace session connected.';
      setStageFix((s) => ({ ...s, phase: 'idle', error: message }));
      appendLog('error', message);
      return;
    }
    const content = stageFixContentFor(params.filePath);
    if (content === null) {
      const message = `Cannot commission stage fix \u2014 ${params.filePath} is not loaded in the editor.`;
      setStageFix((s) => ({ ...s, phase: 'idle', error: message }));
      appendLog('error', message);
      return;
    }
    stageFixControllerRef.current?.abort();
    const controller = new AbortController();
    stageFixControllerRef.current = controller;
    try {
      const sha = await computeContentSha256(content);
      const proposal = await requestStageFix({
        sessionId: sid,
        tool: params.tool,
        stage: params.stageId,
        errorLog: params.errorLog,
        filePath: params.filePath,
        contentSha256: sha,
        attempt: params.attempt,
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      stageFixAttemptRef.current.set(`${params.tool}:${params.stageId}`, proposal.attempt);
      stageFixSelectedRef.current = new Set(proposal.hunks.map((_, i) => i));
      setStageFix((s) => ({
        ...s,
        phase: 'proposed',
        proposal,
        attempt: proposal.attempt,
        maxAttempts: proposal.max_attempts || s.maxAttempts,
        stale: false,
        error: null,
      }));
      upsertStageFixChip({
        proposalId: proposal.proposal_id,
        tool: params.tool,
        stage: params.stageId,
        attempt: proposal.attempt,
        maxAttempts: proposal.max_attempts || 3,
        phase: 'proposed',
      });
      appendLog('info', `Stage fix proposal ${proposal.proposal_id} ready \u2014 review it.`);
    } catch (err) {
      if ((err as { name?: string })?.name === 'AbortError') return;
      if (err instanceof StageFixError && err.status === 409 && err.code === STAGE_FIX_STALE_CONTEXT) {
        setStageFix((s) => ({ ...s, phase: 'proposed', proposal: null, stale: true, error: null }));
        upsertStageFixChip({
          proposalId: '', tool: params.tool, stage: params.stageId,
          attempt: params.attempt, maxAttempts: 3, phase: 'stale',
        });
        appendLog('error', 'Stage fix context is stale \u2014 the file changed since the last snapshot. Refresh and retry.');
        return;
      }
      if (err instanceof StageFixError && err.code === STAGE_FIX_ATTEMPT_CAP_EXCEEDED) {
        setStageFix((s) => ({ ...s, phase: 'idle', capped: true, error: null }));
        upsertStageFixChip({
          proposalId: '', tool: params.tool, stage: params.stageId,
          attempt: params.attempt, maxAttempts: 3, phase: 'capped',
        });
        appendLog('error', err.message);
        return;
      }
      const message = err instanceof Error ? err.message : String(err);
      setStageFix((s) => ({ ...s, phase: 'idle', error: message }));
      appendLog('error', `Stage fix request failed: ${message}`);
    }
  }, [appendLog, stageFixContentFor, upsertStageFixChip, workspaceId]);

  /** Primary entry: failed-chip "Fix with AI" opens the bounded review loop. */
  const handleStageFixRequest = useCallback((tool: ToolId, stageId: string, errorLog: string): void => {
    const target = stageFixTargetFile(errorLog);
    if (!target) {
      const message = 'Cannot commission stage fix \u2014 no target file resolved from the failure.';
      setStageFix(() => ({ ...STAGE_FIX_IDLE, open: true, error: message }));
      appendLog('error', message);
      return;
    }
    const key = `${tool}:${stageId}`;
    const prev = stageFixAttemptRef.current.get(key);
    const attempt = prev === undefined ? 1 : prev + 1;
    stageFixAttemptRef.current.set(key, attempt);
    setStageFix((s) => ({
      ...STAGE_FIX_IDLE,
      open: true,
      phase: 'requesting',
      tool,
      stageId,
      errorLog,
      filePath: target.name,
      attempt,
      // Retain prior-round outcomes for the capped hand-back narrative.
      history: s.tool === tool && s.stageId === stageId ? s.history : [],
    }));
    upsertStageFixChip({ proposalId: '', tool, stage: stageId, attempt, maxAttempts: 3, phase: 'proposed' });
    appendLog('info', `Commissioning AI stage fix for ${tool}/${stageId} (attempt ${attempt}).`);
    void postStageFixAttempt({ tool, stageId, errorLog, filePath: target.name, attempt });
  }, [appendLog, postStageFixAttempt, stageFixTargetFile, upsertStageFixChip]);

  /**
   * ACCEPT — the ONLY mutating click of the loop. Applies the SELECTED hunks
   * to the buffer, flushes via the SAME /api/code/save path as auto-save
   * (save-once), then AUTO re-runs the failed stage exactly once. Conflicts
   * abort the round before anything is written.
   */
  const handleStageFixAcceptAll = useCallback(async (): Promise<void> => {
    const st = stageFix;
    if (!st.proposal || !st.tool || !st.stageId) return;
    const hunks = st.proposal.hunks;
    if (hunks.length === 0) return;
    const hunkFile = hunks[0]?.file ?? '';
    const baseName = hunkFile.split('/').pop() ?? hunkFile;
    const targetPath = files.find((file) => file.name === baseName)?.name ?? st.filePath;
    if (!targetPath) return;
    const content = stageFixContentFor(targetPath);
    if (content === null) {
      const message = `Cannot apply stage fix \u2014 ${targetPath} is not loaded in the editor.`;
      setStageFix((s) => ({ ...s, error: message }));
      appendLog('error', message);
      return;
    }
    const applied = applyHunks(
      content,
      hunks.map((hunk, index) => ({
        hunk_text: hunk.hunk_text,
        accepted: stageFixSelectedRef.current.has(index),
      }))
    );
    if (applied.conflicts.length > 0) {
      const message = `Stage fix aborted \u2014 hunk(s) ${applied.conflicts.join(', ')} no longer match ${targetPath}. Nothing was applied.`;
      setStageFix((s) => ({ ...s, error: message }));
      appendLog('error', message);
      return; // never partial-silent
    }
    setStageFix((s) => ({ ...s, phase: 'saving', error: null }));
    upsertStageFixChip({
      proposalId: st.proposal.proposal_id, tool: st.tool, stage: st.stageId,
      attempt: st.attempt, maxAttempts: st.maxAttempts, phase: 'verifying',
    });
    // Buffer write mirrors handleSecurityFixAccept (:1111-1142 discipline).
    contentCacheRef.current.set(targetPath, applied.content);
    if (selectedFileRef.current?.name === targetPath) {
      editorRef.current?.setValue(applied.content);
    }
    setSaveStates((prev) => ({ ...prev, [targetPath]: 'saved' }));
    try {
      const token = localStorage.getItem('iacgenie_token');
      await fetch('/api/code/save', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: JSON.stringify({ workspace_id: workspaceId, filepath: targetPath, content: applied.content }),
      });
    } catch (err) {
      console.warn('[stage-fix] explicit save failed for', targetPath, err);
      appendLog('error', `Failed to save ${targetPath} after applying the stage fix: ${err instanceof Error ? err.message : String(err)}`);
    }
    appendLog('success', `Stage fix applied to ${targetPath} \u2014 re-running ${st.stageId}.`);
    setStageFix((s) => ({ ...s, phase: 'rerunning' }));
    const ok = await stageRuns.runStage(st.tool, st.stageId);
    if (ok) {
      stageFixAttemptRef.current.delete(`${st.tool}:${st.stageId}`);
      setStageFix((s) => ({ ...s, phase: 'passed' }));
      upsertStageFixChip({
        proposalId: st.proposal.proposal_id, tool: st.tool, stage: st.stageId,
        attempt: st.attempt, maxAttempts: st.maxAttempts, phase: 'passed',
      });
      appendLog('success', `Stage ${st.stageId} passed after the AI fix.`);
      window.setTimeout(() => {
        setStageFix((current) => (current.phase === 'passed' ? STAGE_FIX_IDLE : current));
      }, 900);
      return;
    }
    const nextAttempt = st.attempt + 1;
    const cappedNow = nextAttempt > st.maxAttempts;
    // NOTE: the attempt ref intentionally keeps st.attempt here — the NEXT
    // request (explicit "Try another fix" click) derives prev + 1 itself, so
    // the counter never double-increments.
    setStageFix((s) => ({
      ...s,
      phase: cappedNow ? 'idle' : 'reopened',
      capped: cappedNow,
      attempt: cappedNow ? st.maxAttempts : nextAttempt,
      history: [...s.history, { attempt: st.attempt, outcome: 'failed re-run' }],
    }));
    upsertStageFixChip({
      proposalId: st.proposal.proposal_id, tool: st.tool, stage: st.stageId,
      attempt: cappedNow ? st.maxAttempts : nextAttempt, maxAttempts: st.maxAttempts,
      phase: cappedNow ? 'capped' : 'reopened',
    });
    appendLog(
      cappedNow ? 'error' : 'info',
      cappedNow
        ? `AI could not fix ${st.stageId} in ${st.maxAttempts} attempts \u2014 handing back for manual repair.`
        : `Re-run of ${st.stageId} failed \u2014 attempt ${nextAttempt}/${st.maxAttempts} available.`
    );
  }, [appendLog, files, stageFix, stageFixContentFor, stageRuns, upsertStageFixChip, workspaceId]);

  /** REJECT (explicit Reject button ONLY): buffers stay UNTOUCHED; the refusal is audited. */
  const handleStageFixReject = useCallback((): void => {
    const st = stageFix;
    appendLog('info', `Stage fix proposal ${st.proposal?.proposal_id ?? '(none)'} for ${st.tool ?? '?'}/${st.stageId ?? '?'} rejected \u2014 buffer unchanged.`);
    if (st.tool && st.stageId) {
      upsertStageFixChip({
        proposalId: st.proposal?.proposal_id ?? '', tool: st.tool, stage: st.stageId,
        attempt: st.attempt, maxAttempts: st.maxAttempts, phase: 'rejected',
      });
    }
    setStageFix(STAGE_FIX_IDLE);
  }, [appendLog, stageFix, upsertStageFixChip]);

  /**
   * CLOSE (Esc/X): DISMISS WITHOUT DECIDING — NO audit log and NO reset:
   * the proposal is retained and the chip stays 'proposed' (recoverable).
   */
  const handleStageFixClose = useCallback((): void => {
    setStageFix((s) => ({ ...s, open: false }));
  }, []);

  /** Jump to the hunk's file+line WITHOUT applying anything. */
  const handleStageFixEditInEditor = useCallback((hunkIndex: number): void => {
    const hunk = stageFix.proposal?.hunks[hunkIndex];
    if (!hunk) return;
    const baseName = (hunk.file || '').split('/').pop() ?? hunk.file;
    const line = hunkStartLine(hunk.hunk_text);
    if (!baseName) return;
    const known = files.find((file) => file.name === baseName);
    if (!known) return;
    if (selectedFileRef.current?.name === baseName) {
      revealPosition(line, 1);
      return;
    }
    pendingJumpRef.current = { file: baseName, line, column: 1 };
    onFileSelect(known);
  }, [files, onFileSelect, revealPosition, stageFix.proposal]);

  /** Stale recovery: recompute sha from the CURRENT buffer, re-POST same attempt. */
  const handleStageFixRefresh = useCallback((): void => {
    const st = stageFix;
    if (!st.tool || !st.stageId || !st.filePath) return;
    appendLog('info', `Refreshing stage-fix context for ${st.tool}/${st.stageId} (attempt ${st.attempt}).`);
    void postStageFixAttempt({
      tool: st.tool,
      stageId: st.stageId,
      errorLog: st.errorLog,
      filePath: st.filePath,
      attempt: st.attempt,
    });
  }, [appendLog, postStageFixAttempt, stageFix]);

  /** Reopened phase: explicit "Try another fix" click starts the next attempt. */
  const handleStageFixTryAgain = useCallback((): void => {
    const st = stageFix;
    if (!st.tool || !st.stageId || st.capped) return;
    handleStageFixRequest(st.tool, st.stageId, st.errorLog);
  }, [handleStageFixRequest, stageFix]);

  /** Card hunk-selection toggles mirror into the apply-set ref (no mutation). */
  const handleStageFixToggleHunk = useCallback((index: number, selected: boolean): void => {
    const next = new Set(stageFixSelectedRef.current);
    if (selected) next.add(index);
    else next.delete(index);
    stageFixSelectedRef.current = next;
  }, []);

  // --- T6: quick-fix code actions (lightbulb) -------------------------------
  // Handlers are injected at module scope (ui/codeActions.ts) and read lazily
  // by the provider. Real work lives behind this ref, refreshed every render,
  // so the injection effect runs exactly once and never holds stale bindings
  // (same ref discipline as applyMarkersRef / problemsRef above).
  const codeActionBridgeRef = useRef<{
    runFormat: () => void;
    showLogs: () => void;
    jumpToNext: () => void;
    fixWithAI: (message: string, marker: IMarkerData) => void;
  }>({
    runFormat: () => undefined,
    showLogs: () => undefined,
    jumpToNext: () => undefined,
    fixWithAI: () => undefined,
  });

  codeActionBridgeRef.current = {
    // Deterministic HCL fix: wired through the EXISTING stage-retry path —
    // tofu.runStage('format') is precisely what the repair Retry button calls
    // (RETRYABLE_STAGES maps fmt → 'format'). No range-scoped fmt entry point
    // exists, so the honest title is a stage-level re-run.
    runFormat: () => {
      void tofu.runStage(RETRYABLE_STAGES.fmt).then((ok) => {
        appendLog(
          ok ? 'success' : 'error',
          ok ? 'Re-ran format stage \u2014 succeeded.' : 'Re-ran format stage \u2014 still failing.'
        );
      });
    },
    // T10: the dock belongs to the host shell now — the panel no longer owns
    // panes to switch; keep the bridge shape honest with a no-op.
    showLogs: () => undefined,
    jumpToNext: () => {
      const next = problemsRef.current[0];
      if (next) jumpToProblem(next);
    },
    // T3: the AI action never auto-applies and is no longer security-only —
    // commissionAiFix routes security chips to the P2c remediation loop and
    // every other marker to the stage-fix loop / chat prefill.
    fixWithAI: (message: string, marker: IMarkerData) => {
      const line = typeof marker.startLineNumber === 'number' ? marker.startLineNumber : null;
      const column = typeof marker.startColumn === 'number' ? marker.startColumn : null;
      commissionAiFix({
        id: `code-action-${line ?? 0}-${column ?? 0}`,
        severity: marker.severity === 8 ? 'error' : marker.severity === 4 ? 'warning' : 'info',
        message,
        file: selectedFileRef.current?.name ?? null,
        line,
        column,
        source: 'editor',
      });
    },
  };

  useEffect(() => {
    setCodeActionHandlers({
      getDeterministicFixes: (lang, markers) =>
        lang === 'hcl' &&
        Array.isArray(markers) &&
        markers.some(
          (m) => m && typeof m.message === 'string' && m.message.toLowerCase().includes('format')
        )
          ? [{ title: 'Re-run format stage', run: () => codeActionBridgeRef.current.runFormat() }]
          : [],
      onFixWithAI: (message, marker) => codeActionBridgeRef.current.fixWithAI(message, marker),
      onShowStageLog: () => codeActionBridgeRef.current.showLogs(),
      onJumpToNextError: () => codeActionBridgeRef.current.jumpToNext(),
    });
    return () => setCodeActionHandlers(null);
  }, []);


  // Determine active file content (resolve from cache for lazy-loaded files)
  const activeFile = selectedFile;
  // T2: project-aware language resolution (chef/ansible aware; plaintext fallback).
  const resolvedLanguage = activeFile ? resolveLanguage(activeFile, cmTool) : 'plaintext';

  // T2: report the auto-resolved language upward (StatusBar chip) and keep the
  // live editor model in sync when the override changes mid-session. Guarded —
  // the model only exists once Monaco has mounted.
  const prevEffectiveLangRef = useRef<string | null>(null);
  useEffect(() => {
    onResolvedLanguage?.(resolvedLanguage);
    const effectiveLanguage = languageOverride ?? resolvedLanguage;
    const model = editorRef.current?.getModel();
    if (model) {
      monaco.editor.setModelLanguage(model, effectiveLanguage);
    }
    // T3: markers belong to the PREVIOUS language's diagnostics — clear them
    // when the effective language actually changes (not on every re-render).
    if (prevEffectiveLangRef.current !== null && prevEffectiveLangRef.current !== effectiveLanguage) {
      applyMarkers([], selectedFile?.name ?? null);
    }
    prevEffectiveLangRef.current = effectiveLanguage;
  }, [languageOverride, resolvedLanguage, activeFile, applyMarkers, selectedFile]);

  /**
   * T3/T8 routing map: ProblemsPane `onFixProblem` → `handleFixSecurityProblems`
   * → security `RepairDiffModal`(decisionMode); lightbulb `commissionAiFix`
   * → security chips take the same loop, others → `handleStageFixRequest`
   * → `StageFixProposalCard`, else chat prefill. ONE of the two cards; no new instances.
   *
   * T3 — generalized "Fix with AI" router (named so T8 can reuse it).
   * Security chips keep the P2c guarded remediation loop; everything else
   * commissions the bounded stage-fix loop against the MOST RECENT failed
   * stage (editor tool's track first, then opentofu, then the rest); with no
   * failure anywhere it degrades honestly to chat prefill.
   */
  const commissionAiFix = useCallback(
    (problem: NormalizedProblem): void => {
      const source = typeof problem.source === 'string' ? problem.source : '';
      const scannerPart = source.includes(' \u00b7 ') ? source.split(' \u00b7 ')[0].trim() : '';
      const isSecurityChip =
        source.startsWith('security') ||
        (/^trivy/i.test(scannerPart) || /^checkov/i.test(scannerPart));
      if (isSecurityChip) {
        void handleFixSecurityProblems([problem], 'single');
        return;
      }
      // Candidate tracks: the editor's own tool first (respecting the elected
      // CM pipeline), then opentofu, then any remaining active track.
      const lang = (languageOverride ?? resolvedLanguage).toLowerCase();
      const editorTool: ToolId | null =
        lang === 'hcl' ? 'opentofu'
        : lang === 'ruby' || lang === 'chef' ? 'chef'
        : lang === 'ansible' ? 'ansible'
        : lang === 'puppet' ? 'puppet'
        : null;
      const activeTools = stageTracks.map((track) => track.tool);
      const ordered: ToolId[] = [];
      for (const candidate of [editorTool, 'opentofu' as ToolId | null, ...activeTools]) {
        if (candidate && activeTools.includes(candidate) && !ordered.includes(candidate)) {
          ordered.push(candidate);
        }
      }
      for (const tool of ordered) {
        const stages = stageRuns.tracks[tool]?.stages ?? [];
        for (let i = stages.length - 1; i >= 0; i -= 1) {
          const stage = stages[i];
          if (stage?.status === 'failed') {
            // Prefer the stage's own error log: stageFixTargetFile resolves the
            // target file FROM it (a bare marker message usually names none).
            handleStageFixRequest(tool, stage.id, stage.errorLog ?? problem.message);
            return;
          }
        }
      }
      // Nothing failed yet — fall back to the chat prefill (prop is optional).
      onFixWithAi?.('editor', problem.message);
    },
    [
      handleFixSecurityProblems,
      handleStageFixRequest,
      languageOverride,
      onFixWithAi,
      resolvedLanguage,
      stageRuns.tracks,
      stageTracks,
    ]
  );
  const resolvedContent = activeFile?.content || contentCacheRef.current.get(activeFile?.name || '') || '';

  if (!activeFile && files.length === 0) {
    return (
      <div className={`flex items-center justify-center h-full bg-slate-50 dark:bg-transparent ${className}`}>
        <div className="text-center">
          <div className="text-lg font-medium mb-2 text-slate-700 dark:text-slate-300">
            No Files Generated
          </div>
          <div className="text-sm text-slate-500 dark:text-slate-400">
            Generate infrastructure code to see it here
          </div>
          {/* T11: empty-state CTA — handler optional, button always renders. */}
          <button
            data-testid="empty-state-cta"
            onClick={onEmptyStateCta}
            className="mt-4 px-4 py-2 rounded-md text-sm font-semibold text-white transition-opacity hover:opacity-90"
            style={{ background: 'var(--theme-brand)' }}
          >
            Start a generation
          </button>
        </div>
      </div>
    );
  }

  // GT-3 §4 — banner copy. The lead line and the advice are ours; the middle line is
  // always the server's own wording. Vocabulary follows §5: "workspace session".
  const sessionNoticeLead =
    sessionNotice?.status === 403
      ? 'Not authorized for this tofu session'
      : sessionNotice?.status === 404
      ? 'Workspace session or resource not found'
      : null;
  const sessionNoticeAdvice =
    sessionNotice?.status === 403
      ? 'Switch to a workspace session you own, or sign in again.'
      : sessionNotice?.status === 409 && sessionNotice.stage === 'apply'
      ? 'Approve the current plan before applying.'
      : null;

  return (
    <div
      className={`flex flex-col h-full ${className}`}
      style={{
        background: 'var(--color-m7-editor-bg)',
      }}
    >
      {/* T8: line-tint class rules (theme-token semantics; zero visual
          footprint until tint decorations exist). */}
      <style>{`
.iacgenie-line-tint-error { background-color: var(--theme-err-bg, rgba(248, 113, 113, 0.12)); }
.iacgenie-line-tint-warning { background-color: var(--theme-warn-bg, rgba(251, 191, 36, 0.12)); }
`}</style>


      {/* GT-3 §4 — session-notice banner (403 / 404 / 409), same family as the
          offline/connection band: one alert strip, dismissed by hand. */}
      {sessionNotice && (
        <div
          role="alert"
          className={`flex items-start gap-2 px-4 py-2.5 border-b text-xs ${
            sessionNotice.status === 409
              ? 'border-amber-300 dark:border-amber-700/50 bg-amber-50 dark:bg-amber-950/20 text-amber-700 dark:text-amber-300'
              : 'border-red-300 dark:border-red-900/60 bg-red-50 dark:bg-red-950/20 text-red-600 dark:text-red-400'
          }`}
        >
          {sessionNotice.status === 409 ? (
            <ShieldCheck size={14} className="mt-0.5 shrink-0" />
          ) : (
            <AlertCircle size={14} className="mt-0.5 shrink-0" />
          )}
          <div className="min-w-0 flex-1 space-y-0.5">
            {sessionNoticeLead && <p className="font-bold">{sessionNoticeLead}</p>}
            <p className="font-mono break-words">{sessionNotice.message}</p>
            {sessionNoticeAdvice && <p>{sessionNoticeAdvice}</p>}
          </div>
          <button
            type="button"
            aria-label="Dismiss notification"
            onClick={() => setSessionNotice(null)}
            className="shrink-0 p-0.5 rounded-md hover:bg-black/5 dark:hover:bg-white/10 transition-colors"
          >
            <X size={13} />
          </button>
        </div>
      )}

      {/* Main content: sidebar + editor.
          Layout floor: inside short containers (e.g. the generator's h-[60vh]
          card) the bottom chrome (status bar, plan drawer, PipelineGraph) can
          exceed the available height. With plain `min-h-0` + flex-basis 0 this
          row was squeezed to ZERO and Monaco collapsed to its ~5px floor —
          the "broken/old editor" symptom. A min-height floor keeps the editor
          usable; the shrinkable sections below absorb the deficit instead. */}
      <div className="flex flex-1 min-h-[240px] overflow-hidden">

        {/* Monaco Editor / Diff Editor */}
        <div className="flex-1 min-w-0 h-full relative">
          {/* T7: read-only lock chip while any pipeline stage is running. */}
          {tofu.isExecuting && (() => {
            for (const t of stageTracks) {
              const st = stageRuns.tracks[t.tool]?.stages.find((s) => s.status === 'running');
              if (st) {
                const def = t.stages.find((d) => d.id === st.id);
                const label = def?.label ?? st.id;
                return (
                  <div
                    data-testid="editor-read-only-chip"
                    className="absolute top-2 right-3 z-30 flex items-center gap-1.5 px-2.5 py-1 rounded-md text-xs font-semibold"
                    style={{
                      background: 'var(--theme-panel2)',
                      border: '1px solid var(--theme-toolbar-border)',
                      color: 'var(--theme-toolbar-fg)'
                    }}
                  >
                    <Lock size={11} />
                    Read-only while {label} runs
                  </div>
                );
              }
            }
            return null;
          })()}
          {activeFile && !isDiffMode && (
            <Editor
              height="100%"
              width="100%"
              language={languageOverride ?? resolvedLanguage}
              theme={resolvedTheme === 'dark' ? 'iacgenieHclDark' : 'iacgenieLight'}
              value={resolvedContent}
              onMount={handleEditorDidMount}
              options={{
                fontSize: 13,
                lineHeight: 1.5,
                fontFamily: 'var(--font-mono)',
                minimap: { enabled: true, scale: 0.75, showSlider: 'mouseover' },
                scrollbar: {
                  verticalScrollbarSize: 12,
                  horizontalScrollbarSize: 12,
                  useShadows: false,
                },
                scrollBeyondLastLine: false,
                renderWhitespace: 'selection',
                bracketPairColorization: {
                  enabled: true,
                },
                suggestOnTriggerCharacters: true,
                quickSuggestions: true,
                wordWrap: 'on',
                lineNumbers: 'on',
                folding: true,
                tabSize: 2,
                insertSpaces: true,
                formatOnPaste: true,
                formatOnType: true,
                renderLineHighlight: 'line',
                selectionHighlight: true,
                occurrencesHighlight: 'off',
                smoothScrolling: true,
                cursorBlinking: 'smooth',
                cursorSmoothCaretAnimation: 'on',
                readOnly: tofu.isExecuting,
              }}
            />
          )}

          {activeFile && isDiffMode && (
            <div
              data-testid="diff-baseline-label"
              className="px-3 py-1 text-xs font-semibold border-b"
              style={{
                background: 'var(--theme-panel2)',
                borderColor: 'var(--theme-toolbar-border)',
                color: 'var(--theme-toolbar-fg)'
              }}
            >
              Changes since generation
            </div>
          )}

          {activeFile && isDiffMode && (
            <DiffEditor
              height="100%"
              width="100%"
              language={languageOverride ?? resolvedLanguage}
              theme={resolvedTheme === 'dark' ? 'iacgenieHclDark' : 'iacgenieLight'}
              original={originalContentForDiff || serverBaselineRef.current.get(activeFile?.name ?? '') || resolvedContent}
              modified={resolvedContent}
              options={{
                fontSize: 13,
                lineHeight: 1.5,
                fontFamily: 'var(--font-mono)',
                minimap: { enabled: true, scale: 0.75, showSlider: 'mouseover' },
                scrollbar: {
                  verticalScrollbarSize: 12,
                  horizontalScrollbarSize: 12,
                  useShadows: false,
                },
                renderSideBySide: true,
                scrollBeyondLastLine: false,
                wordWrap: 'on',
                readOnly: true,
              }}
            />
          )}

          {/* T11: skeleton curtain for lazy-loaded files — light token panel,
              no black dim, no CSS backdrop filter (TW 3.4 var-alpha is
              unreliable; color-mix inline instead). Absolute so Monaco never
              reflows. */}
          {activeFile && loadingFiles.has(activeFile.name) && (
            <div
              data-testid="file-loading-skeleton"
              className="absolute inset-0 z-45 flex flex-col items-center justify-center gap-2 p-6"
              style={{ backgroundColor: 'color-mix(in srgb, var(--theme-panel) 80%, transparent)' }}
            >
              <Skeleton variant="text" className="w-3/4 max-w-[320px]" />
              <Skeleton variant="text" className="w-1/2 max-w-[320px]" />
              <Skeleton variant="text" className="w-2/3 max-w-[320px]" />
              <Skeleton variant="text" className="w-1/3 max-w-[320px]" />
              <Skeleton variant="text" className="w-3/5 max-w-[320px]" />
              <Skeleton variant="text" className="w-2/5 max-w-[320px]" />
              <Skeleton variant="text" className="w-1/2 max-w-[320px]" />
              <Skeleton variant="text" className="w-3/4 max-w-[320px]" />
              <div className="text-slate-300 text-sm font-mono animate-pulse">
                Loading {activeFile.name}...
              </div>
            </div>
          )}

          {/* Conflict Resolution Modal */}
          {showConflictModal && (
            <div
              className="absolute inset-0 z-50 flex items-center justify-center"
              style={{ backgroundColor: 'color-mix(in srgb, var(--theme-modal-bg) 95%, transparent)' }}
            >
              <div className="bg-[var(--theme-modal-bg)] border border-[var(--theme-modal-border)] p-5 rounded-lg shadow-xl w-[420px]">
                <h3 className="text-red-400 font-bold mb-2 flex items-center gap-2">
                  Save Conflict Detected
                </h3>
                <p className="text-gray-300 text-sm mb-4">
                  The file was modified externally or by another user while you were offline. Do you want to review the differences or overwrite the external changes with your local version?
                </p>
                <div className="flex justify-end gap-3">
                  <button 
                    onClick={() => {
                      setShowConflictModal(false);
                      setIsDiffMode(true);
                      const offlineFiles = Object.keys(localStorage)
                        .filter(k => k.startsWith('iacgenie_offline:'))
                        .map(k => k.replace('iacgenie_offline:', ''));
                      const baseline = serverBaselineRef.current.get(offlineFiles[0] || activeFile?.name || '');
                      setOriginalContentForDiff(baseline || '// Server version\n\n' + (activeFile?.content || ''));
                    }} 
                    className="px-4 py-2 bg-blue-600 hover:bg-blue-500 text-white rounded text-sm transition-colors"
                  >
                    Review Diff
                  </button>
                  <button 
                    onClick={() => {
                      setShowConflictModal(false);
                      // Remove ALL per-file offline keys plus the legacy key.
                      Object.keys(localStorage)
                        .filter(k => k.startsWith('iacgenie_offline:'))
                        .forEach(k => localStorage.removeItem(k));
                      localStorage.removeItem('iacgenie_offline_files');
                    }}
                    className="px-4 py-2 bg-gray-700 hover:bg-gray-600 text-white rounded text-sm transition-colors"
                  >
                    Overwrite Server
                  </button>
                </div>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* P2c — visible failure surface for the security-fix flow (no silent
          failures). T3: stays a thin PANEL-LEVEL alert above the dock — never
          a pane, never swallowed by a hidden tab. */}
      {securityFix.phase === 'error' && securityFix.error && (
        <div
          role="alert"
          className="flex items-start gap-2 px-4 py-2 border-t border-red-300 dark:border-red-900/60 bg-red-50 dark:bg-red-950/20 text-xs text-red-600 dark:text-red-400"
        >
          <AlertCircle size={13} className="mt-0.5 shrink-0" />
          <p className="flex-1 min-w-0 break-words">{securityFix.error}</p>
          <button
            type="button"
            onClick={clearSecurityFix}
            aria-label="Dismiss security fix error"
            className="shrink-0 text-xs font-semibold hover:underline"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* T7 — panel-level save-error banner (auto-save failures are never
          console-only; Retry re-runs the SAME flush path). */}
      {Object.entries(saveStates).some(([_, state]) => state === 'error') && (
        <div
          role="alert"
          data-testid="save-error-banner"
          className="flex items-start gap-2 px-4 py-2 border-t border-red-300 dark:border-red-900/60 bg-red-50 dark:bg-red-950/20 text-xs text-red-600 dark:text-red-400"
        >
          <AlertCircle size={13} className="mt-0.5 shrink-0" />
          <p className="flex-1 min-w-0 break-words">
            Auto-save failed for {Object.keys(saveStates).find(k => saveStates[k] === 'error')}: check connection
          </p>
          <button
            type="button"
            onClick={() => void flushSave()}
            className="shrink-0 text-xs font-semibold hover:underline mr-2"
          >
            Retry
          </button>
          <button
            type="button"
            onClick={() => {
              const errorFile = Object.keys(saveStates).find(k => saveStates[k] === 'error');
              if (errorFile) {
                setSaveStates(prev => ({ ...prev, [errorFile]: 'unsaved' }));
              }
            }}
            aria-label="Dismiss save error"
            className="shrink-0 text-xs font-semibold hover:underline"
          >
            Dismiss
          </button>
        </div>
      )}


      {/* T8 — stage-fix proposal review card (panel-level overlay, sibling of
          the dock: backdrop + centered card). Esc/backdrop/X close = DISMISS
          without deciding (no audit; proposal stays pending); only the Reject
          button audits a refusal. Renders OUTSIDE the dock like every other
          modal (keep-alive panes untouched). */}
      {stageFix.open && stageFix.tool && stageFix.stageId && (
        <StageFixProposalCard
          proposal={stageFix.proposal}
          error={stageFix.error}
          stale={stageFix.stale}
          capped={stageFix.capped}
          tool={stageFix.tool}
          stage={stageFix.stageId}
          busy={
            stageFix.phase === 'requesting'
              ? 'request'
              : stageFix.phase === 'saving'
                ? 'save'
                : stageFix.phase === 'rerunning'
                  ? 'rerun'
                  : null
          }
          errorExcerpt={stageFix.errorLog || null}
          history={stageFix.history}
          onAcceptHunk={(index) => handleStageFixToggleHunk(index, true)}
          onRejectHunk={(index) => handleStageFixToggleHunk(index, false)}
          onAcceptAll={() => { void handleStageFixAcceptAll(); }}
          onRejectProposal={handleStageFixReject}
          onEditInEditor={handleStageFixEditInEditor}
          onRefreshContext={handleStageFixRefresh}
          onTryAgain={stageFix.phase === 'reopened' ? handleStageFixTryAgain : undefined}
          onOpenInChat={onFixWithAi ? () => onFixWithAi(stageFix.stageId ?? '', stageFix.errorLog) : undefined}
          onClose={handleStageFixClose}
        />
      )}

      {/* VFY-3.4 — simulated-apply confirmation (enumerates the real planned actions) */}
      <SimApplyConfirmModal
        open={confirmApplyOpen}
        sessionId={workspaceId}
        planDoc={planResp?.plan ?? null}
        busy={tofu.stages.find((s) => s.id === 'apply')?.status === 'running'}
        onConfirmed={async () => {
          setConfirmApplyOpen(false);
          const pending = pendingApprovalNodeRef.current;
          pendingApprovalNodeRef.current = null;
          if (pending && pending.tool !== 'opentofu') {
            void stageRuns.runStage(pending.tool, pending.stageId);
          } else {
            // Confirming this modal IS the human approval moment for the
            // CURRENT plan sha: the workspace Plan stage can regenerate the
            // plan after an earlier generation-time approval, which leaves
            // the server holding a newer unapproved sha (apply would 409).
            // Bind approval to the latest plan before applying.
            if (workspaceId) {
              try {
                await approveTofuPlan(workspaceId);
              } catch (err) {
                onAddLog?.({
                  stage: 'tofu_apply',
                  status: 'error',
                  message: `Plan approval failed: ${err instanceof Error ? err.message : String(err)}`,
                });
                return;
              }
            }
            void tofu.runStage('apply');
          }
        }}
        onCancel={() => setConfirmApplyOpen(false)}
      />

      {/* T6 — CM confirmation gate: ansible dry-run-first + host-naming second
          step; chef/puppet single confirm naming their simulated target. NO
          destroy entry point lives here. */}
      <CmApplyConfirmModal
        open={cmConfirmOpen}
        tool={
          cmConfirmTarget && cmConfirmTarget.tool !== 'opentofu'
            ? (cmConfirmTarget.tool as CmTool)
            : 'ansible'
        }
        stageId={cmConfirmTarget?.stageId ?? 'deploy'}
        busy={
          cmConfirmTarget != null &&
          (stageRuns.tracks[cmConfirmTarget.tool]?.stages ?? []).some(
            (s) => s.status === 'running'
          )
        }
        onConfirmed={({ dryRun }) => {
          setCmConfirmOpen(false);
          const target = cmConfirmTarget;
          setCmConfirmTarget(null);
          if (!target || target.tool === 'opentofu') return;
          // Log the operator's explicit choice (ansible dry-run vs real run).
          onAddLog?.({
            stage: 'cm_confirm',
            status: 'info',
            message:
              target.tool === 'ansible'
                ? dryRun
                  ? `Confirmed ansible ${target.stageId} as DRY RUN (--check)`
                  : `Confirmed ansible ${target.stageId} as REAL RUN`
                : `Confirmed ${target.tool} ${target.stageId}`,
          });
          if (target.tool === 'ansible') {
            void stageRuns.runStage('ansible', dryRun ? 'check' : target.stageId);
          } else {
            void stageRuns.runStage(target.tool, target.stageId);
          }
        }}
        onCancel={() => {
          setCmConfirmOpen(false);
          setCmConfirmTarget(null);
        }}
      />

      {/* AI repair review modal (VFY-1.4) */}
      <RepairDiffModal
        open={repairsOpen}
        sessionId={workspaceId}
        themeMode={resolvedTheme}
        meta={repairMeta}
        diffs={repairDiffs}
        history={repairHistory}
        busy={repairBusy}
        onClose={() => setRepairsOpen(false)}
        onAccept={handleRepairAccept}
        onRevert={() => { void handleRepairRevert(); }}
        onRetry={() => { void handleRepairRetry(); }}
        onRefresh={() => { void probeRepairDiff(); }}
      />

      {/* P2c — security-fix proposal decision (same overlay, decision flavour) */}
      <RepairDiffModal
        open={securityModalOpen}
        sessionId={workspaceId}
        themeMode={resolvedTheme}
        decisionMode
        meta={
          securityFix.proposal
            ? {
                snapshotName: securityFix.proposal.id,
                stage: 'security',
                createdAt: securityFix.proposal.created_at,
              }
            : null
        }
        diffs={securityFix.proposal?.diff_files ?? []}
        history={[]}
        onClose={handleSecurityFixClose}
        onReject={handleSecurityFixReject}
        onAccept={() => { void handleSecurityFixAccept(); }}
        onOpenInChat={onFixWithAi ? () => onFixWithAi('security', securityFix.proposal?.id ?? '') : undefined}
      />
    </div>
  );
};

export default MonacoWorkspacePanel;
