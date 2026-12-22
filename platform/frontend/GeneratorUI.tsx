// SPDX-License-Identifier: MPL-2.0
import React, { useState, useCallback, useEffect, useMemo, useRef } from 'react';
import { CloudProvider, GeneratedCode, GeneratedFile, LogEntry, GenerationStatus, ValidationStepLog, PipelinePhase, PhaseStatus, DiagramInfo } from './types';
import { startGeneration, pollGenerationStatus, downloadProject, submitClarifyAnswer } from './services/geminiService';
import Button from './ui/Button';
import { AVAILABLE_MODELS } from './constants.ts';
import { useAppStore, type Project } from './store/useAppStore';
import { useProjectStore } from './store/useProjectStore';
import toast from 'react-hot-toast';
import { getAuthHeaders } from './services/authHeaders';
import { usePipelineWebSocket } from './hooks/usePipelineWebSocket';
import PromptCanvas from './pipeline/PromptCanvas';
// Lazy-loaded: monaco-editor (4.7MB) must not block the initial paint.
const MonacoWorkspacePanel = React.lazy(() => import('./ui/MonacoWorkspacePanel'));
import { LABELS } from './hooks/useTofuStages';
import AiChatPromptBar from './ui/AiChatPromptBar';
import IdeWorkspaceShell from './ui/IdeWorkspaceShell';
import type { RailPlanSummary } from './ui/AiSidePanel';
import { LANGUAGES_FOR_OVERRIDE } from './ui/monaco-themes';

// AI Infra IDE v2 promptBar slash commands (approved mock: promptBar row).
// Defined HERE rather than exported from AiChatPromptBar because several
// GeneratorUI tests vi.mock('../ui/AiChatPromptBar') with a default-only
// factory — a new named export there would break those mocks.
const IDE_SLASH_COMMANDS = [
  { label: '/fix', insert: 'Fix the error in the active file: ' },
  { label: '/scan', insert: 'Run a security scan and report findings: ' },
  { label: '/plan', insert: 'Show the OpenTofu plan preview: ' },
  { label: '/explain', insert: 'Explain what this stack provisions: ' },
];
import { RailPhaseState } from './pipeline/PipelineRail';
import ConversationalClarifyAgent from './pipeline/ConversationalClarifyAgent';
import InlineReviewPanel from './pipeline/InlineReviewPanel';
import PlanApprovalPanel from './pipeline/PlanApprovalPanel';
import { approveTofuPlan } from './services/tofuPlanService';
import { parseSpecPayload, type SpecCmTool } from './pipeline/compositeSpec';
import type { StageFixProposalSummary } from './services/stageFixService';
// P5.1 — proactive CM-tool election at the review gate (mixed-request UX).
import CmToolElectionHint, { electionNeeded } from './pipeline/CmToolElectionHint';
import { projectService } from './services/projectService';
import UnifiedAgentLog from './pipeline/UnifiedAgentLog';
import { motion } from 'framer-motion';
import {
  AlertTriangle, CircleAlert, Check,
  // T9 (IDE Pro): activity-bar rail icons.
  Files, Search, GitBranch, ShieldCheck, Sparkles,
} from 'lucide-react';
import GeneratingPlaceholder from './pipeline/GeneratingPlaceholder';
import { workflowService } from './services/workflowService';
import { deploymentService } from './deploymentService';
// U1.1/U1.2 — first-run starter prompt hand-off + provider pre-flight gate.
import ProviderUnreachableDialog from './components/ProviderUnreachableDialog';
import { useGenerationPreflight } from './hooks/useGenerationPreflight';
import { takeStarterPrompt } from './components/firstRunState';
// P3.1 — entry-mode links must work WITHOUT a Router wrapper (three suites render bare),
// so they go through the router bridge instead of <Link>/useNavigate.
import { navigateInternal } from './lib/routerBridge';

// ---------------------------------------------------------------------------
// T9 (IDE Pro campaign) — integration-wiring imports. COMPOSITION ONLY: every
// region below is an existing, already-tested component; GeneratorUI only
// picks what to render into which shell slot (plan "Global architecture
// decisions" #1/#3: state egress by callback props, no context refactor).
// ---------------------------------------------------------------------------
import ProblemsPane from './ui/ProblemsPane';
import { securityFindingsToProblems } from './ui/diagnosticsMarkers';
import type { SecurityFinding } from './ui/diagnosticsMarkers';
// T5 (main-mount cutover) — directory-scoped workspace components + pure
// derivation core replace the Runbar/file-tree chrome on the results mount.
import DirectoryTree from './ui/workspace/DirectoryTree';
import ScopedTabBar from './ui/workspace/ScopedTabBar';
import ScopedPipelinePanel from './ui/workspace/ScopedPipelinePanel';
import type { ConsoleLine } from './ui/workspace/TrackConsole';
import {
  deriveDirectoryModel,
  deriveTrackState,
  deriveDirBadge,
  attributeStageToTrack,
} from './ui/workspace/trackModel';
import type { ScanStatus, TrackState, DirBadge, DirectoryModel } from './ui/workspace/trackModel';
import { getPipeline } from './constants/stagePipelines';
// Aliased: the panel's run-state egress shape stays; T5 removed every Runbar
// element usage from this host (the acceptance grep for the JSX tag pins 0).
import type { RunbarState as PanelRunState } from './ui/MonacoWorkspacePanel';
import SecurityPanel, { securityFindingKey } from './ui/ide/SecurityPanel';
import ScmPanel from './ui/ide/ScmPanel';
import AiAssistantPanel from './ui/ide/AiAssistantPanel';
import type { AiPatchProposal } from './ui/ide/AiAssistantPanel';
import {
  approveProposal,
  rejectProposal,
  createSecurityFixProposal,
} from './services/remediationService';
import type { RemediationProposal } from './services/remediationService';

// ---------------------------------------------------------------------------
// REST fallback for generated code
//
// The WS `session_complete` frame is the PRIMARY carrier of generated files,
// but frames get lost (subscription race, proxy coalescing, reconnect). The
// worker persists the same list to the job row, so GET /api/workflow/<sid>/code
// is the safety net that keeps Monaco from starving on a missed frame.
// ---------------------------------------------------------------------------

/** Dig the file array out of whichever REST envelope we were handed. */
const pickFileList = (payload: unknown): unknown[] => {
  if (Array.isArray(payload)) return payload;
  if (!payload || typeof payload !== 'object') return [];
  const obj = payload as Record<string, unknown>;
  for (const key of ['files', 'code']) {
    if (Array.isArray(obj[key])) return obj[key] as unknown[];
  }
  if (obj.data) return pickFileList(obj.data);
  return [];
};

/** Coerce raw entries into the WS `session_complete` shape ({name,content,language}). */
const toGeneratedFiles = (entries: unknown[]): GeneratedCode =>
  entries
    .filter((entry): entry is Record<string, unknown> => !!entry && typeof entry === 'object')
    .map((entry) => {
      const name = String(entry.name ?? entry.filename ?? '');
      const language =
        (typeof entry.language === 'string' && entry.language) ||
        (name.toLowerCase().endsWith('.md') ? 'markdown' : 'hcl');
      return {
        ...(entry as Partial<GeneratedFile>),
        name,
        content: typeof entry.content === 'string' ? entry.content : String(entry.content ?? ''),
        language,
      } as GeneratedFile;
    })
    .filter((file) => Boolean(file.name));

/** Fetch + normalise the persisted file list for one session/job id. */
const fetchPersistedCode = async (sessionId: string): Promise<GeneratedCode> => {
  // Preferred: the typed service (central auth / token-refresh / error envelope).
  try {
    const response = (await workflowService.getSessionCode(sessionId)) as unknown;
    const files = toGeneratedFiles(pickFileList((response as any)?.data ?? response));
    if (files.length > 0) return files;
  } catch (err) {
    console.warn('[GeneratorUI] workflowService.getSessionCode failed; retrying via fetch:', err);
  }
  // Safety net: same-origin fetch with the bearer token, like the other ad-hoc
  // REST calls in this component (covers apiClient envelope/token mismatches).
  try {
    const token = localStorage.getItem('iacgenie_token');
    const res = await fetch(`/api/workflow/${sessionId}/code`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (!res.ok) return [];
    return toGeneratedFiles(pickFileList(await res.json()));
  } catch (err) {
    console.warn('[GeneratorUI] REST code fallback failed:', err);
    return [];
  }
};

// ---------------------------------------------------------------------------
// Reload continuity — adopt the newest STILL-LIVE workflow session
//
// `jobId` is component-local state, so a page reload / tab recycle forgets the
// live session pointer while the backend pipeline keeps running underneath
// (parked at HUMAN_REVIEW, mid-CODING, ...). GET /api/workflow is user-scoped,
// so the freshest ACTIVE row can only belong to the signed-in user; handing its
// id to the very same `setJobId` path handleGenerate uses reattaches
// usePipelineWebSocket(jobId) and every downstream status / phase / clarify
// effect — no duplicated transport logic anywhere.
//
// Terminal rows are left behind on purpose: a finished run belongs to the
// results + download path, not to a resumed live session.
// ---------------------------------------------------------------------------

/** Non-terminal workflow states worth reattaching to after a reload. */
const RESUMABLE_SESSION_STATES = new Set([
  'CLARIFY',
  'HUMAN_REVIEW',
  'CODING',
  'VALIDATING',
  'PLANNING',
  'APPLYING',
  'APPLING', // historical spelling still emitted by older workers
  'TESTING',
]);

/** Hard dead ends — never adopted, whatever their timestamps claim. */
const TERMINAL_SESSION_STATES = new Set(['COMPLETED', 'FAILED', 'ABORTED']);

/** BUG 3 — fast rungs, then 20s ticks until the ~8min window; past the window
 *  the review panel's own gate timer unlocks Approve with an honest warning. */
const DIAGRAM_POLL_LADDER = [0, 10_000, 30_000, 60_000];
const DIAGRAM_POLL_EXTENSION_MS = 20_000;
const DIAGRAM_POLL_WINDOW_MS = 8 * 60_000;

/**
 * Epoch millis for either timestamp flavour the API ships: POSIX seconds
 * (Session.created_at is `time.time()`) or an ISO-8601 string.
 */
const toEpochMillis = (value: unknown): number => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value < 1e11 ? value * 1000 : value;
  }
  if (typeof value === 'string' && value.trim() !== '') {
    const parsedIso = Date.parse(value);
    if (!Number.isNaN(parsedIso)) return parsedIso;
    const parsedNumeric = Number(value);
    if (Number.isFinite(parsedNumeric)) {
      return parsedNumeric < 1e11 ? parsedNumeric * 1000 : parsedNumeric;
    }
  }
  return Number.NEGATIVE_INFINITY;
};

/** Same id precedence geminiService applies to POST /api/workflow/start. */
const sessionRowId = (item: Record<string, unknown>): string =>
  String(item.id ?? item.session_id ?? item.build_id ?? '').trim();

/** Newest resumable session id inside one GET /api/workflow page, else null. */
const pickMostRecentResumableSession = (rows: unknown): string | null => {
  if (!Array.isArray(rows)) return null;

  let pickedId: string | null = null;
  let pickedTimestamp = Number.NEGATIVE_INFINITY;

  for (const row of rows) {
    if (!row || typeof row !== 'object') continue;
    const item = row as Record<string, unknown>;
    const state = String(item.status ?? '').trim().toUpperCase();
    if (!RESUMABLE_SESSION_STATES.has(state) || TERMINAL_SESSION_STATES.has(state)) continue;

    const id = sessionRowId(item);
    if (!id) continue;

    const stamp = Math.max(toEpochMillis(item.updated_at), toEpochMillis(item.created_at));
    // Strict `>` keeps the API's own ordering (newest first) as the tie-break
    // when timestamps are missing or unparsable.
    if (pickedId === null || stamp > pickedTimestamp) {
      pickedId = id;
      pickedTimestamp = stamp;
    }
  }

  return pickedId;
};

/** Friendly labels for the honest generating checklist (rail-parity naming). */
const PHASE_LABELS: Record<string, string> = {
  clarify: 'Clarification',
  init: 'Initialization',
  generate: 'AI generation',
  format: 'Formatting',
  static_analysis: 'Static analysis',
  validate: 'Validation',
  plan_review: 'Plan review',
  plan: 'Planning',
  apply_review: 'Apply review',
  apply: 'Apply',
  escalate: 'Escalation',
  complete: 'Complete',
  configure: 'Configuration',
  verify: 'Verification',
};

/** BUG 1 — hard cap on the pre-question clarification waiting window. */
const AWAIT_CLARIFY_TIMEOUT_MS = 60_000;

/** BUG 6 — post-approve REST reconciliation budget. */
const RECONCILE_INTERVAL_MS = 5_000;
const RECONCILE_MAX_TICKS = 30; // immediate tick + ~2.5 minutes

/** Defensive submit fallback: the textarea now starts EMPTY (starter chips),
 *  but a blank submit must never fire an empty job — fall back to the historic
 *  default example prompt instead of sending nothing. */
const FALLBACK_STARTER_PROMPT =
  'Deploy an EKS cluster with Redis and install OpenLiteSpeed with Helm and cert-manager in us-west-2';

/** Compact token counts for the success banner chips (12400 -> "12.4k"). */
// T10 — conversation rail message ids. jsdom has no crypto.randomUUID, so a
// module-level monotonic counter keeps ids stable and unique per session.
let railMsgSeq = 0;

const compactTokenCount = (value: number): string =>
  value >= 1000 ? `${(value / 1000).toFixed(1)}k` : String(value);

// ---------------------------------------------------------------------------
// T9 (IDE Pro) — Search sidebar (plan risk R2, DECIDED): a client-side filter
// over `generatedCode` (filename + content, case-insensitive). No ripgrep
// backend exists; results are honest matches over the loaded files only.
// Picking a result selects the file and, when the hit was a content line,
// asks the host to reveal that line in the editor.
// ---------------------------------------------------------------------------
interface SearchHit {
  file: GeneratedFile;
  /** 1-based line number when the hit is a content match; null for name hits. */
  line: number | null;
  excerpt: string;
}

const MAX_SEARCH_HITS_PER_FILE = 5;

const SearchSidebar: React.FC<{
  files: GeneratedFile[] | null;
  onPick: (file: GeneratedFile, line: number | null) => void;
}> = ({ files, onPick }) => {
  const [query, setQuery] = useState('');
  const trimmed = query.trim().toLowerCase();

  const hits = useMemo<SearchHit[]>(() => {
    if (!trimmed || !Array.isArray(files)) return [];
    const out: SearchHit[] = [];
    for (const file of files) {
      if (!file || typeof file.name !== 'string') continue;
      let contentHits = 0;
      if (file.name.toLowerCase().includes(trimmed)) {
        out.push({ file, line: null, excerpt: file.name });
      }
      const lines = typeof file.content === 'string' ? file.content.split('\n') : [];
      for (let i = 0; i < lines.length && contentHits < MAX_SEARCH_HITS_PER_FILE; i += 1) {
        if (!lines[i].toLowerCase().includes(trimmed)) continue;
        contentHits += 1;
        out.push({ file, line: i + 1, excerpt: lines[i].trim() });
      }
    }
    return out;
  }, [files, trimmed]);

  return (
    <div data-testid="search-panel" className="flex flex-col min-h-0 p-2 gap-2">
      <input
        type="search"
        value={query}
        data-testid="search-input"
        placeholder="Search generated files…"
        aria-label="Search generated files"
        onChange={(e) => setQuery(e.target.value)}
        className="w-full rounded-md px-2 py-1.5 text-[12px] font-mono outline-none border"
        style={{
          background: 'var(--theme-panel2)',
          borderColor: 'var(--theme-line)',
          color: 'var(--theme-tx)',
        }}
      />
      {trimmed && hits.length === 0 && (
        <p data-testid="search-empty" className="text-[11px] px-1" style={{ color: 'var(--theme-tx3)' }}>
          No matches in the loaded files.
        </p>
      )}
      <ul className="flex flex-col gap-0.5" role="listbox" aria-label="Search results">
        {hits.map((hit, index) => (
          <li key={`${hit.file.name}:${hit.line ?? 'name'}:${index}`}>
            <button
              type="button"
              data-testid="search-result"
              onClick={() => onPick(hit.file, hit.line)}
              className="w-full text-left rounded-md px-2 py-1 hover:bg-[var(--theme-activity-hover)]"
              title={`${hit.file.name}${hit.line != null ? `:${hit.line}` : ''}`}
            >
              <span className="block text-[11px] font-mono truncate" style={{ color: 'var(--theme-tx2)' }}>
                {hit.file.name}
                {hit.line != null ? `:${hit.line}` : ''}
              </span>
              {hit.line != null && (
                <span className="block text-[10.5px] font-mono truncate" style={{ color: 'var(--theme-tx4)' }}>
                  {hit.excerpt}
                </span>
              )}
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
};

const GeneratorUI: React.FC = () => {
  const {
    generatorConfig,
    setGeneratorConfig,
    modelConfigs,
    lastGenerationMetadata,
    currentProject,
    setProject,
    hasProjectEditAccess,
  } = useAppStore();
  const { currentProjectId } = useProjectStore();
  const { model, provider } = generatorConfig;

  const [prompt, setPrompt] = useState<string>(() => takeStarterPrompt() || '');
  
  const [generationStatus, setGenerationStatus] = useState<GenerationStatus>('pending');
  const [validationLogs, setValidationLogs] = useState<ValidationStepLog[]>([]);
  const [generatedCode, setGeneratedCode] = useState<GeneratedCode | null>(null);
  const [errorMessage, setError] = useState<string | null>(null);
  const [lastCompletedJobId, setLastCompletedJobId] = useState<string | null>(null);
  const [generationElapsedMs, setGenerationElapsedMs] = useState(0);
  const [jobId, setJobId] = useState<string | null>(null);
  const [_loadingConfigs, setLoadingConfigs] = useState(false);

  const [selectedFile, setSelectedFile] = useState<GeneratedFile | null>(null);

  // T10 — AI rail conversation + plan summary (rail restructure).
  const [railMessages, setRailMessages] = useState<Array<{ id: string; role: 'user' | 'system'; text: string }>>([]);
  const [railPlanSummary, setRailPlanSummary] = useState<RailPlanSummary | null>(null);

  // T2 — language detection + StatusBar chip override popover.
  const [detectedLanguage, setDetectedLanguage] = useState<string | null>(null);
  const [languageOverride, setLanguageOverride] = useState<string | null>(null);
  const [langMenuOpen, setLangMenuOpen] = useState(false);

  // T2 — close the language menu on outside mousedown and on Esc (menu only —
  // unrelated to the T8 stage-fix Esc handling).
  useEffect(() => {
    if (!langMenuOpen) return;
    const onDocMouseDown = (e: MouseEvent) => {
      const target = e.target as HTMLElement | null;
      if (target && target.closest('[data-testid="ide-language-menu"]')) return;
      setLangMenuOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setLangMenuOpen(false);
    };
    document.addEventListener('mousedown', onDocMouseDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onDocMouseDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [langMenuOpen]);

  const [gitRepos, setGitRepos] = useState<any[]>([]);
  const [promptValue, setPromptValue] = useState('');
  // T8 — structured stage-fix loop chips for the AI rail (props-driven; no store).
  const [stageFixProposals, setStageFixProposals] = useState<StageFixProposalSummary[]>([]);

  // ---- T9 (IDE Pro) integration-wiring state --------------------------------
  // Activity-bar selection (explorer | search | scm | problems | security | ai).
  const [activePanel, setActivePanel] = useState<
    'explorer' | 'search' | 'scm' | 'problems' | 'security' | 'ai'
  >('explorer');
  // Read-only projection of the panel's ribbon/stage run state (T8 egress).
  const [runbarState, setRunbarState] = useState<PanelRunState | null>(null);
  // Imperative seams INTO MonacoWorkspacePanel (nonce props, T8).
  // T5: `tool` qualifies the target track — the scoped panel's NextAction
  // passes it so shared stage ids resolve against the right tool first.
  const [runStageRequest, setRunStageRequest] = useState<{ stageId: string; nonce: number; tool?: string } | null>(null);
  // T5 — directory-scoped workspace: selected dir + per-dir remembered file
  // (sketch `activeFile[dir]`). Declared HERE, with the other T9 integration
  // state, ABOVE the F2 early return — hook-order pin: GeneratorUI.hookOrder.
  const [selectedDir, setSelectedDir] = useState<string | null>(null);
  const [activeFileByDir, setActiveFileByDir] = useState<Record<string, string>>({});
  const [revealTarget, setRevealTarget] = useState<{ file: string; line: number; nonce: number } | null>(null);
  // Security scan consumer (POST /api/tofu/<sid>/security) — GeneratorUI-side,
  // because the panel keeps its own copy behind an internal hook (DO-NOT-EDIT).
  const [securityFindings, setSecurityFindings] = useState<SecurityFinding[]>([]);
  const [localScanStatus, setLocalScanStatus] = useState<ScanStatus>('idle');
  const [securityDisabled, setSecurityDisabled] = useState(false);
  // R5 — ignore semantics are session-local ONLY, honestly labelled
  // "hidden this session" by SecurityPanel. Persistent ignores need backend
  // support and are out of campaign scope.
  const [ignoredSecurityKeys, setIgnoredSecurityKeys] = useState<Set<string>>(new Set());
  // Guarded remediation proposals commissioned from SecurityPanel "Fix with AI".
  const [remediationProposals, setRemediationProposals] = useState<RemediationProposal[]>([]);
  // Bottom dock: active tab index + visibility (view:toggle-terminal flips it).
  const [dockTab, setDockTab] = useState(0);
  const [dockVisible, setDockVisible] = useState(true);

  // Deploy Now — inline confirmation panel (no reusable deployment modal exists).
  const [deployConfirmOpen, setDeployConfirmOpen] = useState(false);
  const [deploySubmitting, setDeploySubmitting] = useState(false);

  // Terminal dock: null follows the stage default (expanded while generating);
  // an explicit user toggle wins over the stage default.
  const [terminalOverride, setTerminalOverride] = useState<boolean | null>(null);

  const addLog = useCallback((newLog: Omit<LogEntry, 'timestamp'>) => {
    const timestamp = new Date().toISOString();
    setValidationLogs(prev => [...prev, { ...newLog, timestamp }]);
  }, []);

  // Use the reactive usePipelineWebSocket hook
  const {
    status: wsStatus,
    rawStatus: wsRawStatus,
    logs: wsLogs,
    connected: wsConnected,
    clarifyQuestions: wsClarifyQuestions,
    clarifyOptions: wsClarifyOptions,
    setClarifyQuestions: setWsClarifyQuestions,
    refinedSpec,
    generatedCode: wsGeneratedCode,
    diagramState: wsDiagramState,
  } = usePipelineWebSocket(jobId);

  // Track phase history for DAG visualization
  const [phaseHistory, setPhaseHistory] = useState<Array<{phase: string; status: PhaseStatus; startedAt?: string; duration?: number}>>([]);
  // Maps WebSocket state strings to PipelinePhase enum values
  const wsToPipelinePhase: Record<string, PipelinePhase> = {
    'CLARIFY': 'clarify',
    'GENERATING': 'generate',
    'FORMATTING': 'format',
    'STATIC_ANALYSIS': 'static_analysis',
    'INITIALIZING': 'init',
    'VALIDATING': 'validate',
    'PLAN_REVIEW': 'plan_review',
    'PLANNING': 'plan',
    'APPLY_REVIEW': 'apply_review',
    'APPLYING': 'apply',
    'GIT_PUSH': 'complete',
    'CI_TRIGGER': 'complete',
    'CI_MONITOR': 'complete',
    'ESCALATE': 'escalate',
    'COMPLETED': 'complete',
    'FAILED': 'complete',
    'HUMAN_REVIEW': 'plan_review',
  };
  const [currentPhase, setCurrentPhase] = useState<PipelinePhase | null>(null);
  const [phaseStartTimes, setPhaseStartTimes] = useState<Record<string, number>>({});

  const [loadingApproval, setLoadingApproval] = useState(false);
  // BUG 1 — honest waiting latch: set when a FRESH prompt is submitted; the
  // clarification window owns the screen (its built-in "Thinking…" state)
  // until the first question arrives or the job observably progresses.
  const [awaitingClarify, setAwaitingClarify] = useState(false);
  // BUG 6 — approved latch: once the approve POST resolves successfully for a
  // job, the review screen is left optimistically and Approve can never re-fire
  // for the same job (client-side half of the duplicate-dispatch guard).
  const [approvedJobId, setApprovedJobId] = useState<string | null>(null);
  // Cards 5/6 — WHICH review gate holds this session (approve→spec-loop fix).
  // null/'spec_approval' ⇒ legacy spec review panel; 'plan_approval' ⇒ plan
  // view; 'other' ⇒ escalation reason + retry. Latch release never clears it.
  const [pendingHumanGate, setPendingHumanGate] = useState<string | null>(null);
  const [escalationReason, setEscalationReason] = useState<string>('');
  // P5.1 — in-flight "save elected CM tool as project default" from the review gate.
  const [electingCmTool, setElectingCmTool] = useState(false);

  // Clarification UI state
  const [clarifyQuestions, setClarifyQuestions] = useState<string[]>([]);
  const [, setClarifyAnswers] = useState<string[]>([]);
  const [submittingClarification, setSubmittingClarification] = useState(false);
  const [clarifyRound, setClarifyRound] = useState(0);

  // Sync WebSocket clarify questions into local state (real-time override)
  useEffect(() => {
    if (wsClarifyQuestions && wsClarifyQuestions.length > 0) {
      setClarifyQuestions(wsClarifyQuestions);
      // Reset answers when new questions arrive from WebSocket
      setClarifyAnswers(new Array(wsClarifyQuestions.length).fill(''));
      setClarifyRound((r) => r + 1);
    } else if (wsClarifyQuestions && wsClarifyQuestions.length === 0) {
      // Clear local state when clarification completes
      setClarifyQuestions([]);
    }
  }, [wsClarifyQuestions, setWsClarifyQuestions]);

  // Sync pipeline store for DAG / interrupt modal (shared with PipelineDetailView patterns)
  useEffect(() => {
    if (!jobId || wsStatus === 'pending') return;

    const state = wsStatus as string;

    const pipelinePhase = wsToPipelinePhase[state] || state.toLowerCase();

    // Track phase transitions for DAG nodes
    if (pipelinePhase !== currentPhase) {
      // Finalize previous phase if it was running
      if (currentPhase && phaseStartTimes[currentPhase]) {
        setPhaseHistory(prev => {
          const idx = prev.findIndex(p => p.phase === currentPhase && p.status === 'running');
          if (idx >= 0) {
            const updated = [...prev];
            const entry = { ...updated[idx], status: 'success' as PhaseStatus, duration: Date.now() - (phaseStartTimes[currentPhase] || Date.now()) };
            updated[idx] = entry;
            return updated;
          }
          return prev;
        });
      }
      // Start new phase
      setCurrentPhase(pipelinePhase as PipelinePhase);
      setPhaseStartTimes(prev => ({ ...prev, [pipelinePhase]: Date.now() }));
      setPhaseHistory(prev => {
        const exists = prev.find(p => p.phase === pipelinePhase);
        if (!exists) {
          return [...prev, { phase: pipelinePhase, status: 'running' as PhaseStatus, startedAt: new Date().toISOString() }];
        }
        return prev;
      });
    }

    // Complete phase on session_complete or session_failed
    if (state === 'completed' || state === 'failed') {
      if (currentPhase && phaseStartTimes[currentPhase]) {
        setPhaseHistory(prev => {
          const idx = prev.findIndex(p => p.phase === currentPhase && p.status === 'running');
          if (idx >= 0) {
            const updated = [...prev];
            updated[idx] = {
              ...updated[idx],
              status: state === 'failed' ? ('failed' as PhaseStatus) : ('success' as PhaseStatus),
              duration: Date.now() - (phaseStartTimes[currentPhase] || Date.now()),
            };
            return updated;
          }
          return prev;
        });
      }
    }

    // Clear on job done
    if ((state === 'completed' || state === 'failed') && jobId) {
      setTimeout(() => { setCurrentPhase(null); setPhaseStartTimes({}); }, 5000);
    }
  }, [wsStatus, jobId, currentPhase, phaseStartTimes, wsToPipelinePhase]);

  // F1 — REST fallback for generated code.
  // Fires once when a job id appears and again whenever the raw WS status
  // enters HUMAN_REVIEW / COMPLETED (the two moments the worker has already
  // persisted the file list). Never clobbers files the WS did deliver.
  const codeFallbackRef = useRef({
    opened: new Set<string>(),
    transitions: new Set<string>(),
    inflight: new Set<string>(),
  });
  const activeJobIdRef = useRef<string | null>(null);

  useEffect(() => {
    activeJobIdRef.current = jobId;
  }, [jobId]);

  useEffect(() => {
    if (!jobId) return;
    // Nothing to recover when the socket already handed us the file list.
    const wsDelivered =
      Array.isArray(wsGeneratedCode) && (wsGeneratedCode as GeneratedCode).length > 0;
    if (wsDelivered) return;
    if (generatedCode && generatedCode.length > 0) return;

    const trackers = codeFallbackRef.current;
    const openingOnce = !trackers.opened.has(jobId);
    const transitionKey = `${jobId}:${wsRawStatus}`;
    const statusFlip =
      (wsRawStatus === 'HUMAN_REVIEW' || wsRawStatus === 'COMPLETED') &&
      !trackers.transitions.has(transitionKey);
    if (!openingOnce && !statusFlip) return;

    if (openingOnce) trackers.opened.add(jobId);
    if (statusFlip) trackers.transitions.add(transitionKey);
    if (trackers.inflight.has(jobId)) return; // one pull per job at a time

    trackers.inflight.add(jobId);
    void (async () => {
      try {
        const files = await fetchPersistedCode(jobId);
        // Drop the result if the job moved on, or if the WS beat us to it.
        if (files.length === 0 || activeJobIdRef.current !== jobId) return;
        setGeneratedCode((prev) => (prev && prev.length > 0 ? prev : files));
        setSelectedFile((prev) => prev ?? files[0] ?? null);
      } finally {
        trackers.inflight.delete(jobId);
      }
    })();
  }, [jobId, wsRawStatus, generatedCode, wsGeneratedCode]);

  // Reload continuity — one-shot probe for a session that outlived the tab.
  // Deliberately guarded twice: `jobId` present means a run already owns the
  // screen, and the settled latch stops the post-completion `setJobId(null)`
  // hand-off from dragging the user back onto a session they just watched end.
  const sessionProbeSettledRef = useRef(false);
  useEffect(() => {
    if (jobId || sessionProbeSettledRef.current) return;
    sessionProbeSettledRef.current = true;

    let cancelled = false;
    const adoptLatestSession = async () => {
      try {
        const response = await workflowService.getPipelines({ limit: 50 });
        if (cancelled) return;

        // Envelope first (`{success,data}`), bare page second, junk last.
        const payload: any = (response as any)?.data ?? response;
        const rows = Array.isArray(payload)
          ? payload
          : Array.isArray(payload?.sessions)
            ? payload.sessions
            : [];

        const resumableId = pickMostRecentResumableSession(rows);
        if (!resumableId) return;
        // A generation started while we were fetching owns the screen now.
        if (activeJobIdRef.current) return;

        setJobId(resumableId);
        setGenerationStatus('running');
        addLog({
          stage: 'generate',
          status: 'running',
          message: `Reattached to the in-progress session ${resumableId} — resuming where it left off.`,
        });
      } catch (err) {
        // Probe is opportunistic: any failure leaves the intro screen intact.
        console.warn('[GeneratorUI] session continuity probe failed:', err);
      }
    };

    void adoptLatestSession();
    return () => {
      cancelled = true;
    };
  }, [jobId, addLog]);

  // Log WebSocket connection state transitions
  useEffect(() => {
    if (!jobId) return;
    if (wsConnected) {
      addLog({ stage: 'generate', status: 'success', message: 'Real-time WebSocket event channel connected successfully.' });
    } else {
      addLog({ stage: 'generate', status: 'running', message: 'Waiting for WebSocket event channel to connect...' });
    }
  }, [wsConnected, jobId, addLog]);

  // Watchdog timeout to detect if pipeline is stuck without phase transitions
  useEffect(() => {
    if (!jobId) return;
    
    const timeoutId = setTimeout(async () => {
      // If we are still pending / haven't received any phase transition after 15s
      if (wsRawStatus === 'IDLE' || wsRawStatus === 'PENDING' || !wsRawStatus) {
        try {
          const status = await pollGenerationStatus(jobId);
          if (status.status === 'running') {
            addLog({ stage: 'generate', status: 'running', message: 'Generation job is queued in Celery worker — awaiting first event...' });
          } else if (status.status === 'failed') {
            addLog({ stage: 'generate', status: 'error', message: `Generation job failed: ${(status as any).message || 'Unknown error'}` });
          } else {
            addLog({
              stage: 'generate',
              status: 'running',
              message: 'Diagnostic: The generation job is queued, but no phase transition events have been received. Checking celery worker and redis status...'
            });
          }
        } catch (pollErr) {
          addLog({
            stage: 'generate',
            status: 'running',
            message: 'Diagnostic: The generation job is queued, but no phase transition events have been received. Polling failed — worker may not have consumed yet.'
          });
        }
      }
    }, 15000);
    
    return () => clearTimeout(timeoutId);
  }, [jobId, wsRawStatus, addLog]);

  // BUG 1 — fall through as soon as the job observably progresses past the
  // pre-clarify status set (IDLE/PENDING/''/CLARIFY). HUMAN_REVIEW without
  // questions lands on the review branch below; GENERATING/CODING/… land on
  // the generating branch.
  useEffect(() => {
    if (!jobId || !awaitingClarify) return;
    const progressed =
      wsRawStatus !== 'IDLE' &&
      wsRawStatus !== 'PENDING' &&
      wsRawStatus !== '' &&
      wsRawStatus !== 'CLARIFY';
    // Code landing is unambiguous progress past clarify too — the draft
    // workspace (REST fallback lane) must stay reachable even when no status
    // frame ever arrives.
    const codeLanded =
      (Array.isArray(generatedCode) && generatedCode.length > 0) ||
      (Array.isArray(wsGeneratedCode) && (wsGeneratedCode as GeneratedCode).length > 0);
    if (progressed || codeLanded) setAwaitingClarify(false);
  }, [jobId, awaitingClarify, wsRawStatus, generatedCode, wsGeneratedCode]);

  // BUG 1 — hard 60s cap keyed to the job (not restarted by status churn).
  useEffect(() => {
    if (!jobId || !awaitingClarify) return;
    const timer = setTimeout(() => setAwaitingClarify(false), AWAIT_CLARIFY_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [jobId, awaitingClarify]);

  // BUG 6 — release the latch when the session genuinely RETURNS to human
  // review AFTER coding started (escalation), so the gate can reappear. The
  // ref ignores the pre-approval HUMAN_REVIEW window (the backend's CODING
  // broadcast may lag the POST resolution by milliseconds).
  const sawProgressPastReviewRef = useRef(false);
  useEffect(() => {
    if (!approvedJobId) {
      sawProgressPastReviewRef.current = false;
      return;
    }
    const preProgress =
      wsRawStatus === 'IDLE' || wsRawStatus === 'PENDING' || wsRawStatus === '' || wsRawStatus === 'HUMAN_REVIEW';
    if (!preProgress) sawProgressPastReviewRef.current = true;
    else if (wsRawStatus === 'HUMAN_REVIEW' && sawProgressPastReviewRef.current) {
      sawProgressPastReviewRef.current = false;
      setApprovedJobId(null);
    }
  }, [wsRawStatus, approvedJobId]);

  // Fetch clarification questions when status transitions to CLARIFY or HUMAN_REVIEW
  useEffect(() => {
    if ((wsRawStatus !== 'CLARIFY' && wsRawStatus !== 'HUMAN_REVIEW') || !jobId) return;

    const fetchQuestions = async () => {
      try {
        const statusResponse = await pollGenerationStatus(jobId);
        // Cards 5/6 — gate-aware pause: record WHICH gate holds the session so
        // the review screen renders the matching panel. Absent/null keeps the
        // legacy spec panel (backward compatible with old sessions). Runs on
        // every CLARIFY/HUMAN_REVIEW transition — including the flip back to
        // HUMAN_REVIEW after progress, exactly the loop moment.
        setPendingHumanGate(statusResponse.pending_human_gate ?? null);
        setEscalationReason(statusResponse.escalation_reason || '');
        // Look for clarification questions in logs or a dedicated field
        const clarifyLogs = statusResponse.logs.filter(
          (l) => l.stage === 'clarify' && l.message.includes('Question')
        );
        if (clarifyLogs.length > 0) {
          const questions = clarifyLogs.map((l) =>
            l.message.replace(/^Question\s*\d*[:\-]?\s*/i, '')
          );
          if (questions.length > 0) {
            setClarifyQuestions(questions);
            setClarifyAnswers(new Array(questions.length).fill(''));
            setClarifyRound((r) => r + 1);
            addLog({ stage: 'clarify', status: 'running', message: `Clarification needed: ${questions.length} question${questions.length > 1 ? 's' : ''} for you to answer.` });
            return;
          }
        }
        // Fallback: try to extract questions from any clarify-stage logs
        const allClarifyLogs = statusResponse.logs.filter((l) => l.stage === 'clarify');
        if (allClarifyLogs.length > 0) {
          const questions: string[] = [];
          for (const log of allClarifyLogs) {
            const match = log.message.match(/Question\s*\d*[:\-]?\s*(.+)$/i);
            if (match) questions.push(match[1].trim());
          }
          if (questions.length > 0) {
            setClarifyQuestions(questions);
            setClarifyAnswers(new Array(questions.length).fill(''));
            setClarifyRound((r) => r + 1);
            addLog({ stage: 'clarify', status: 'running', message: `Clarification needed: ${questions.length} question${questions.length > 1 ? 's' : ''} for you to answer.` });
            return;
          }
        }
      } catch (err) {
        console.error('Failed to fetch clarification questions:', err);
      }
    };

    fetchQuestions();
  }, [wsRawStatus, jobId, addLog]);

  // R2 race fix — the phase-transition frame broadcasts when ENTERING
  // HUMAN_REVIEW, but the pending_human_gate stamp commits ~50ms later in the
  // worker finalizer. A one-shot poll landing inside that window reads
  // gate=null and sticks the legacy spec panel on a PLAN-gate pause until a
  // manual reload. While parked at HUMAN_REVIEW, re-poll the gate metadata on
  // a bounded interval; idempotent setStates make repeat polls free, and the
  // interval clears on status change/unmount. No WS-layer redesign.
  useEffect(() => {
    if (wsRawStatus !== 'HUMAN_REVIEW' || !jobId) return;

    const refetchGateInfo = async () => {
      try {
        const statusResponse = await pollGenerationStatus(jobId);
        setPendingHumanGate(statusResponse.pending_human_gate ?? null);
        setEscalationReason(statusResponse.escalation_reason || '');
      } catch (err) {
        console.error('Failed to refresh human-review gate info:', err);
      }
    };

    const timer = window.setInterval(refetchGateInfo, 4000);
    return () => window.clearInterval(timer);
  }, [wsRawStatus, jobId]);

  // T4 — architecture-diagram gate (DesignReviewPanel). REST poll fallback so
  // a missed `diagram_ready` frame (or a page reload) still surfaces the
  // panel. Bounded retry ladder 0/10/30/60s while pending; stops early on
  // ready/error. A `diagram_ready` WS frame triggers an immediate refetch
  // (the frame itself carries no XML).
  const [diagramInfo, setDiagramInfo] = useState<DiagramInfo | null>(null);
  const diagramPollRef = useRef({
    jobKey: '',
    attempts: 0,
    startedAt: 0,
    timer: null as ReturnType<typeof setTimeout> | null,
  });

  const fetchDiagram = useCallback(async (id: string): Promise<DiagramInfo | null> => {
    try {
      const resp: any = await workflowService.getDiagram(id);
      if (activeJobIdRef.current !== id) return null;
      if (!resp || resp.success === false) return null;
      const data = resp.data ?? {};
      const info: DiagramInfo = {
        status: ((data.status as DiagramInfo['status']) || 'pending'),
        artifactKey: data.artifact_key ?? null,
        error: data.error ?? null,
        xml: data.xml ?? null,
      };
      setDiagramInfo(info);
      return info;
    } catch (err) {
      console.error('Failed to fetch diagram:', err);
      return null;
    }
  }, []);

  useEffect(() => {
    const poll = diagramPollRef.current;
    if (poll.timer) {
      clearTimeout(poll.timer);
      poll.timer = null;
    }
    if (!jobId || wsRawStatus !== 'HUMAN_REVIEW') {
      // Job changed away from review — never inherit a stale diagram.
      poll.jobKey = '';
      poll.attempts = 0;
      poll.startedAt = 0;
      setDiagramInfo(null);
      return;
    }
    if (poll.jobKey !== jobId) {
      poll.jobKey = jobId;
      poll.attempts = 0;
      poll.startedAt = Date.now();
      setDiagramInfo(null);
    }
    let cancelled = false;
    const runAttempt = async () => {
      const info = await fetchDiagram(jobId);
      if (cancelled || activeJobIdRef.current !== jobId) return;
      if (info && info.status !== 'pending') return; // settled — stop polling
      // BUG 3 — diagram tasks can run 400+s behind sidecar retries; stopping
      // at 60s left a permanently stale 'pending'. Extend with 20s ticks up
      // to the window; a late diagram_ready WS frame still refetches (below).
      if (poll.attempts < DIAGRAM_POLL_LADDER.length) {
        poll.attempts += 1;
        poll.timer = setTimeout(runAttempt, DIAGRAM_POLL_LADDER[poll.attempts]);
      } else if (Date.now() - poll.startedAt < DIAGRAM_POLL_WINDOW_MS) {
        poll.timer = setTimeout(runAttempt, DIAGRAM_POLL_EXTENSION_MS);
      }
      // Window exhausted — stop; InlineReviewPanel's gate timer owns the
      // unlock-with-warning from here.
    };
    if (DIAGRAM_POLL_LADDER[poll.attempts] === 0) {
      void runAttempt();
    } else {
      poll.timer = setTimeout(runAttempt, DIAGRAM_POLL_LADDER[poll.attempts]);
    }
    return () => {
      cancelled = true;
      if (poll.timer) {
        clearTimeout(poll.timer);
        poll.timer = null;
      }
    };
  }, [jobId, wsRawStatus, fetchDiagram]);

  // WS override — a diagram_ready frame (including re-export re-broadcasts)
  // means the artifact changed; refetch immediately for the fresh XML.
  useEffect(() => {
    if (!wsDiagramState || !jobId || wsRawStatus !== 'HUMAN_REVIEW') return;
    void fetchDiagram(jobId);
  }, [wsDiagramState, jobId, wsRawStatus, fetchDiagram]);

  // Handle clarification submission
  const handleClarifySubmit = async (message: string, selectedOptionValue?: string) => {
    if (!jobId || clarifyQuestions.length === 0) return;

    if (!message.trim() && !selectedOptionValue) {
      toast.error(`Please provide an answer before submitting.`);
      return;
    }

    setSubmittingClarification(true);
    try {
      const response = await submitClarifyAnswer(jobId, message.trim(), selectedOptionValue);

      if (response.status === 'questions') {
        const newQuestions = response.questions || (response.message ? [response.message] : []);
        if (newQuestions.length > 0) {
          // More questions — update the form (append to history happens inside ConversationalClarifyAgent)
          setClarifyQuestions(prev => [...prev, ...newQuestions]);
          // Note: we don't need to manually set options here as it will come from the WebSocket event,
          // but the backend API response might also include them. The WS will trigger a state update.
          addLog({ stage: 'clarify', status: 'running', message: `Round ${clarifyRound + 1}: Received AI response.` });
        }

      } else if (response.status === 'review' || response.status === 'coding') {
        // Clarification complete — awaiting human review (or proceeding to generation)
        addLog({ stage: 'clarify', status: 'success', message: 'Clarification complete. Review the plan below and approve to proceed.' });
        toast.success('Clarification complete! Please review the infrastructure plan.');
        // Clear clarification state so the ConversationalClarifyAgent disappears
        // and the InlineReviewPanel can appear via the human_review_requested WS event.
        setClarifyQuestions([]);
        setClarifyAnswers([]);
      } else {
        addLog({ stage: 'clarify', status: 'error', message: 'Unexpected response from clarification service.' });
        toast.error('Unexpected response. Please try again.');
      }
    } catch (err: any) {
      console.error('Failed to submit clarification answer:', err);
      toast.error(`Clarification submission failed: ${err.message}`);
      addLog({ stage: 'clarify', status: 'error', message: `Clarification submission failed: ${err.message}` });
    } finally {
      setSubmittingClarification(false);
    }
  };

  // Handle clarification cancel (skip clarification, let job continue)
  const handleClarifyCancel = async () => {
    if (!jobId) return;
    try {
      await workflowService.approvePhase(jobId);
      addLog({ stage: 'clarify', status: 'success', message: 'Clarification skipped. Resuming generation...' });
      toast.success('Clarification skipped. Generation in progress...');
      setClarifyQuestions([]);
      setClarifyAnswers([]);
    } catch (err: any) {
      toast.error(`Failed to skip clarification: ${err.message}`);
    }
  };

  // Synchronize WebSocket logs and status to component state
  useEffect(() => {
    if (jobId && wsLogs.length > 0) {
      setValidationLogs(wsLogs);
    }
  }, [wsLogs, jobId]);

  useEffect(() => {
    if (jobId && wsStatus !== 'pending') {
      setGenerationStatus(wsStatus as any);
    }
  }, [wsStatus, jobId]);

  // Track elapsed time during active generation
  useEffect(() => {
    if (!jobId || generationStatus !== 'running') {
      setGenerationElapsedMs(0);
      return;
    }
    const start = Date.now();
    const id = setInterval(() => {
      setGenerationElapsedMs(Date.now() - start);
    }, 500);
    return () => clearInterval(id);
  }, [jobId, generationStatus]);

  // Handle successful job completion and retrieve generated files
  useEffect(() => {
    if (!jobId || wsStatus !== 'completed') return;

    const fetchCompletedCode = async () => {
      // Use WebSocket-delivered code as primary source (already has file content)
      if (wsGeneratedCode && Array.isArray(wsGeneratedCode) && wsGeneratedCode.length > 0) {
        console.log('[GeneratorUI] Using code from WebSocket session_complete event:', wsGeneratedCode.length, 'files');
        setGeneratedCode(wsGeneratedCode);
        setGenerationStatus('completed');

        const readmeFile = wsGeneratedCode.find(file => file.name.toLowerCase().includes('readme.md'));
        setSelectedFile(readmeFile || wsGeneratedCode[0] || null);
        addLog({ stage: 'finalize', status: 'success', message: `✅ All files generated successfully (${wsGeneratedCode.length} files). Ready for deployment or download.` });
        setLastCompletedJobId(jobId);
        setJobId(null);
        return;
      }
      console.log('[GeneratorUI] WebSocket has no files, falling back to status endpoint polling...');

      // Fallback: poll the status endpoint for generated code with retries
      // (coders can take minutes; 5x1.5s raced ahead of completion)
      const maxRetries = 60;
      const delayMs = 3000;
      for (let attempt = 1; attempt <= maxRetries; attempt++) {
        try {
          addLog({ stage: 'finalize', status: 'running', message: `Fetching generated code files via status endpoint (attempt ${attempt}/${maxRetries})...` });
          const statusResponse = await pollGenerationStatus(jobId);
          if (statusResponse.code && statusResponse.code.length > 0) {
            console.log('[GeneratorUI] Received code from status endpoint:', statusResponse.code.length, 'files');
            setGeneratedCode(statusResponse.code);
            setGenerationStatus('completed');

            if (lastGenerationMetadata?.failoverFrom && lastGenerationMetadata?.failoverTo) {
              toast(
                `Model switched from ${lastGenerationMetadata.failoverFrom} → ${lastGenerationMetadata.failoverTo} due to primary model failure`,
                { duration: 6000, icon: '🔄', className: 'bg-amber-500' }
              );
            }

            const readmeFile = statusResponse.code.find(file => file.name.toLowerCase().includes('readme.md'));
            setSelectedFile(readmeFile || statusResponse.code[0] || null);
            addLog({ stage: 'finalize', status: 'success', message: `✅ All files generated successfully (${statusResponse.code.length} files). Ready for deployment or download.` });
            setLastCompletedJobId(jobId);
            setJobId(null);
            return;
          }
          console.warn(`[GeneratorUI] Attempt ${attempt} returned no code files. Job status: ${statusResponse.status}`);
        } catch (pollError: any) {
          console.error('[GeneratorUI] Attempt', attempt, 'failed:', pollError);
        }
        if (attempt < maxRetries) {
          await new Promise(resolve => setTimeout(resolve, delayMs));
        }
      }

      console.error('[GeneratorUI] Status endpoint returned no code files after all retries');
      setError("Generation completed but no code was returned.");
      setGenerationStatus('failed');
      setJobId(null);
    };

    fetchCompletedCode();
  }, [wsStatus, jobId, addLog, wsGeneratedCode, lastGenerationMetadata]);

  // Handle failed generation jobs
  useEffect(() => {
    if (!jobId || wsStatus !== 'failed') return;

    const handleFailedJob = async () => {
      try {
        const statusResponse = await pollGenerationStatus(jobId);
        const lastLog = statusResponse.logs[statusResponse.logs.length - 1];
        const errorMessage = lastLog?.message || 'Generation failed with an unknown error.';
        setError(errorMessage);
      } catch (pollError) {
        setError('Generation failed.');
      } finally {
        setGenerationStatus('failed');
        setJobId(null);
      }
    };

    handleFailedJob();
  }, [wsStatus, jobId]);

  // Fetch Git Repositories configurations for validation
  useEffect(() => {
    const fetchGitRepos = async () => {
      if (!currentProjectId) return;
      try {
        const token = localStorage.getItem('iacgenie_token');
        const res = await fetch(`/api/git-repositories/${currentProjectId}`, {
          headers: {
            'Authorization': `Bearer ${token}`
          }
        });
        if (res.ok) {
          const data = await res.json();
          const repos = data.repositories || data.result || [];
          setGitRepos(repos);
        }
      } catch (err) {
        console.error('Failed to load git repositories:', err);
      }
    };
    fetchGitRepos();
  }, [currentProjectId]);

  const handleGenerate = useCallback(async (iterationPrompt?: string, baseJobId?: string) => {
    if (!currentProjectId) {
      toast.error('Select a project first.');
      return;
    }
    console.log("Generate Infrastructure button clicked. Starting generation process...");
    setGenerationStatus('running');
    setError(null);
    setGeneratedCode(null);
    setSelectedFile(null);
    setValidationLogs([]);

    const activePrompt = (iterationPrompt || prompt).trim() || FALLBACK_STARTER_PROMPT;
    const modelName = AVAILABLE_MODELS.find(m => m.id === model)?.name || 'AI model';
    addLog({ stage: 'generate', status: 'running', message: `Queueing generation job for ${modelName}...` });

    try {
      const projectId = currentProjectId;
      const selectedCfg = modelConfigs.find(cfg => (cfg.model_name || (cfg as any).model) === model);
      const modelConfigId = selectedCfg ? selectedCfg.id : undefined;
      const { job_id } = await startGeneration(activePrompt, model, provider, projectId, baseJobId, modelConfigId);
      setJobId(job_id);
      // BUG 1 — land DIRECTLY on the clarification window instead of flashing
      // the generating checklist while the worker dials in. Resumed/adopted
      // sessions never pass through here, so they keep their derived stage.
      setAwaitingClarify(true);
      // BUG 6 — new job = new lifecycle: clear any stale approved latch.
      setApprovedJobId(null);
      addLog({ stage: 'generate', status: 'success', message: `Job queued successfully with ID: ${job_id}` });
    } catch (err: any) {
      console.error("Failed to start generation job:", err);
      const errorMessage = err.message || 'An unexpected error occurred.';
      setError(errorMessage);
      setGenerationStatus('failed');
      addLog({ stage: 'error', status: 'error', message: errorMessage });
      setJobId(null);
    }
  }, [prompt, model, provider, currentProjectId, addLog]);

  const handleIterate = useCallback((iterationPrompt: string) => {
    const activeJobId = jobId || lastCompletedJobId;
    if (!activeJobId) {
      toast.error('No base job available to iterate upon.');
      return;
    }
    handleGenerate(iterationPrompt, activeJobId);
  }, [jobId, lastCompletedJobId, handleGenerate]);

  const handleDownloadZip = useCallback(async () => {
    const activeJobId = jobId || lastCompletedJobId;
    if (!activeJobId) {
      toast.error('No job active or completed for download.');
      return;
    }
    
    try {
      addLog({stage: 'finalize', status: 'running', message: 'Preparing ZIP file for download...'});
      
      await downloadProject(activeJobId);
      
      addLog({stage: 'finalize', status: 'success', message: 'Project ZIP file downloaded successfully.'});
      toast.success('Project ZIP downloaded successfully!');
    } catch (err: any) {
      addLog({stage: 'error', status: 'error', message: `Failed to download ZIP: ${err.message}`});
      toast.error(`Failed to download ZIP: ${err.message}`);
    }
  }, [jobId, lastCompletedJobId, addLog]);

  // Action: Deploy Now — creates a deployment from the completed generation
  // (files live under the session id), then hands off to the deployments page.
  const handleConfirmDeploy = async () => {
    const generationId = jobId || lastCompletedJobId;
    if (!generationId || !currentProjectId) {
      toast.error('No completed generation available to deploy.');
      return;
    }
    setDeploySubmitting(true);
    try {
      await deploymentService.createDeployment(currentProjectId, {
        generationId,
        provider: String(provider),
        region: 'us-west-2',
        credentialsId: '',
      });
      toast.success('Deployment created from the latest generation.');
      setDeployConfirmOpen(false);
      navigateInternal('/deployments');
    } catch (err: any) {
      toast.error(`Failed to create deployment: ${err.message || 'Unknown error'}`);
    } finally {
      setDeploySubmitting(false);
    }
  };

  // BUG 6 — post-approve REST reconciliation. The approve transition emits no
  // phase frame of its own from the API process, and the resume task shares
  // the 'generations' queue with slow diagram tasks, so the UI polls the job
  // status directly: an immediate tick plus every 5s, bounded to ~2.5 minutes.
  // Terminal states are surfaced honestly; 'running'/'pending' just keeps the
  // optimistic screen alive while the worker catches up.
  const approvalReconcileRef = useRef({
    jobId: '',
    timer: null as ReturnType<typeof setInterval> | null,
    ticks: 0,
  });

  const stopApprovalReconciliation = useCallback(() => {
    const rec = approvalReconcileRef.current;
    if (rec.timer) clearInterval(rec.timer);
    rec.timer = null;
    rec.jobId = '';
    rec.ticks = 0;
  }, []);

  const runApprovalReconcileTick = useCallback(async (id: string) => {
    const rec = approvalReconcileRef.current;
    if (rec.jobId !== id || activeJobIdRef.current !== id) {
      stopApprovalReconciliation();
      return;
    }
    rec.ticks += 1;
    try {
      const status = await pollGenerationStatus(id);
      if (approvalReconcileRef.current.jobId !== id) return; // superseded
      if (status.status === 'failed') {
        stopApprovalReconciliation();
        const lastLog = status.logs?.[status.logs.length - 1];
        setError(lastLog?.message || 'Code generation failed after approval.');
        setGenerationStatus('failed');
        setApprovedJobId(null);
        setJobId(null);
        return;
      }
      if (status.status === 'completed') {
        const files = await fetchPersistedCode(id);
        if (files.length > 0) {
          stopApprovalReconciliation();
          setGeneratedCode(files);
          setSelectedFile(files[0] ?? null);
          setGenerationStatus('completed');
          setLastCompletedJobId(id);
          setApprovedJobId(null);
          setJobId(null);
          addLog({ stage: 'finalize', status: 'success', message: `✅ All files generated successfully (${files.length} files). Ready for deployment or download.` });
          return;
        }
        if (rec.ticks >= RECONCILE_MAX_TICKS) {
          stopApprovalReconciliation();
          setError('Generation completed but no code was returned.');
          setGenerationStatus('failed');
          setApprovedJobId(null);
          setJobId(null);
        }
        return; // keep polling for the file list until the budget runs out
      }
      if (rec.ticks >= RECONCILE_MAX_TICKS) {
        // Bounded honesty: stop the timer; the live WS stream still owns
        // progress from here (and the backend now broadcasts the CODING
        // transition at approve time).
        stopApprovalReconciliation();
        addLog({
          stage: 'generate',
          status: 'running',
          message: 'Still waiting for the first generation event — the worker may be busy with another job. This page keeps listening.',
        });
      }
    } catch {
      // Transient poll failures are ignored; the tick budget bounds the loop.
    }
  }, [stopApprovalReconciliation, addLog]);

  const startApprovalReconciliation = useCallback((id: string) => {
    stopApprovalReconciliation();
    const rec = approvalReconcileRef.current;
    rec.jobId = id;
    void runApprovalReconcileTick(id); // immediate first tick (snappy UX + tests)
    rec.timer = setInterval(() => {
      void runApprovalReconcileTick(id);
    }, RECONCILE_INTERVAL_MS);
  }, [stopApprovalReconciliation, runApprovalReconcileTick]);

  useEffect(() => stopApprovalReconciliation, [stopApprovalReconciliation]);

  // Action: Approval Resumption (human review approve)
  const handleApproveResumption = async () => {
    if (!jobId) return;
    setLoadingApproval(true);
    try {
      const res = await workflowService.approvePhase(jobId);
      // Honesty backstop (P5.1): apiClient RESOLVES HTTP errors instead of
      // throwing (e.g. 409 CM_TOOL_REQUIRED from the review gate). Surface them
      // instead of toasting a false success; the success path is untouched.
      if (res && res.success === false) {
        toast.error('Approval failed: ' + (res.error?.message ?? 'Server error'));
        return;
      }
      // BUG 6 — latch FIRST: the review screen leaves immediately (stage
      // derivation forces 'generating') and the button can never re-fire for
      // this job. The backend replay guard is the second line of defense.
      const approvedFor = jobId;
      setApprovedJobId(approvedFor);
      startApprovalReconciliation(approvedFor);
      toast.success('Approved — starting code generation…');
      // Reset the UI to show the generating progress state
      setGenerationStatus('running');
      setGeneratedCode(null);
      setSelectedFile(null);
      setError(null);
      // Reset phase tracking for the generation phase
      setPhaseHistory(prev => [
        ...prev.map(p => p.status === 'running' ? { ...p, status: 'success' as PhaseStatus } : p),
        { phase: 'generate', status: 'running' as PhaseStatus, startedAt: new Date().toISOString() },
      ]);
      setCurrentPhase('generate' as PipelinePhase);
      setPhaseStartTimes(prev => ({ ...prev, generate: Date.now() }));
      addLog({ stage: 'generate', status: 'running', message: 'Plan approved. Code generation starting...' });
    } catch (err: any) {
      toast.error('Approval failed: ' + (err.message || 'Server error'));
    } finally {
      setLoadingApproval(false);
    }
  };

  // Cards 5/6 — SD1 two-step resume after PLAN approval: register the plan
  // approval FIRST (POST /api/tofu/<sid>/plan/approve), THEN dispatch the
  // workflow resume (human-review/approve with action:"approve"). A failed
  // plan approval must NOT resume the workflow — the apply gate would reject
  // the un-approved sha forever.
  const handleApprovePlanGate = async () => {
    if (!jobId) return;
    try {
      await approveTofuPlan(jobId);
    } catch (err: any) {
      toast.error('Plan approval failed: ' + (err?.message || 'Server error'));
      return;
    }
    await handleApproveResumption();
  };

  // P5.1: elect the project-default CM tool from the review gate, then auto-retry
  // the gated approve (the election was assumed to be the only blocker; if the
  // retry fails for another reason the backstop toast above surfaces it).
  const handleElectCmTool = async (tool: SpecCmTool) => {
    if (!currentProjectId) return;
    setElectingCmTool(true);
    try {
      // `as never` mirrors CmSettingsPanel.handleSaveTool: services/projectService
      // types its verb against the narrow IDatabaseAdapter.Project row.
      const saved = await projectService.updateProject(
        currentProjectId,
        { cm_tool: tool } as never
      );
      setProject({ ...(currentProject ?? ({} as Project)), ...saved, cm_tool: tool });
      toast.success(`Project default set to ${tool}. Resuming…`);
      await handleApproveResumption(); // auto-retry the gated approve
    } catch (err) {
      toast.error(
        'Could not save the configuration tool: ' + (err instanceof Error ? err.message : String(err))
      );
    } finally {
      setElectingCmTool(false);
    }
  };

  // Action: Abort Pipeline
  const handleAbortResumption = async () => {
    if (!jobId) return;
    try {
      await workflowService.abortSession(jobId);
      toast.success('Pipeline execution aborted.');
      setGenerationStatus('failed');
      setJobId(null);
    } catch (err: any) {
      toast.error('Abort failed: ' + (err.message || 'Server error'));
    }
  };





  // Fetch model configs for the current project
  useEffect(() => {
    const fetchConfigs = async () => {
      if (!currentProjectId) return;
      
      setLoadingConfigs(true);
      try {
        const headers = getAuthHeaders();
        const res = await fetch(`/api/model-configs/${currentProjectId}`, {
          headers
        });
        if (res.ok) {
          const data = await res.json();
          const configs = data.configs || [];
          if (configs.length > 0) {
            const firstCfg = configs[0];
            const mName = firstCfg?.model_name || firstCfg?.model || firstCfg?.id || '';
            setGeneratorConfig({ model: mName });
            useAppStore.setState({ modelConfigs: configs });
          } else {
            // Pre-select Ollama Llama 3 (Local) as default since no config exists
            setGeneratorConfig({ model: 'ollama-llama3', provider: 'Ollama' as any });
            useAppStore.setState({ modelConfigs: [] });
          }
        } else {
          // Fallback: Pre-select Ollama Llama 3 (Local)
          setGeneratorConfig({ model: 'ollama-llama3', provider: 'Ollama' as any });
          useAppStore.setState({ modelConfigs: [] });
        }
      } catch (error) {
        console.log('No model configuration found for project, falling back to Ollama');
        setGeneratorConfig({ model: 'ollama-llama3', provider: 'Ollama' as any });
        useAppStore.setState({ modelConfigs: [] });
      }
      setLoadingConfigs(false);
    };
    fetchConfigs();
  }, [currentProjectId, setGeneratorConfig]);

  const isLoading = generationStatus === 'running';

  
  // Validate if the model selection is local or if we have a custom configuration
  const isLocalModel = model && model.startsWith('ollama-');
  const configuredModel = modelConfigs.length > 0 ? modelConfigs[0] : null;
  const canGenerate = !!configuredModel || isLocalModel;

  // U1.2 — pre-flight the provider before spending a run on it. Healthy probe:
  // silent pass-through. Unreachable: blocking dialog that STILL lets the user
  // continue (their call, logged) instead of a dead end.
  const generationPreflight = useGenerationPreflight({
    baseUrl: configuredModel?.base_url,
    model,
    onProceed: () => { void handleGenerate(); },
  });

  const requestGeneration = () => {
    if (!canGenerate) {
      toast.error('Please configure a model in Project Settings or select a local Ollama model before generating.');
      return;
    }
    void generationPreflight.request();
  };

  // P2.2: composite runs may enter the optional CM phases; they join the rail
  // order ONLY once actually observed (same membership pattern as the detail
  // view), so legacy rails are byte-identical.
  const pipelinePhaseOrder: PipelinePhase[] = React.useMemo(() => {
    const order: PipelinePhase[] = [
      'clarify', 'generate', 'format', 'static_analysis', 'init', 'validate',
      'plan_review', 'plan', 'apply_review', 'apply', 'escalate', 'complete',
    ];
    if (phaseHistory.some((entry) => entry.phase === 'configure')) order.push('configure');
    if (phaseHistory.some((entry) => entry.phase === 'verify')) order.push('verify');
    return order;
  }, [phaseHistory]);

  // Spec payload shared by the CM-election hint (P5.1) below.
  const parsedRefinedSpec = React.useMemo(
    () => parseSpecPayload(refinedSpec).parsed,
    [refinedSpec]
  );

  // P5.1: proactive election hint — renders only when the spec declares a CM
  // component AND the project default is still 'none' (flat/legacy specs never
  // qualify). Stale/absent currentProject fails open to 'none' by design.
  const projectCmTool = currentProject?.cm_tool ?? 'none';
  const electionTool = React.useMemo(
    () => electionNeeded(parsedRefinedSpec, projectCmTool),
    [parsedRefinedSpec, projectCmTool]
  );

  const railPhaseStates = React.useMemo(() => {
    const states: Record<string, RailPhaseState> = {};
    phaseHistory.forEach(p => {
      if (p.status === 'success' || p.status === ('completed' as any)) states[p.phase] = 'completed';
      else if (p.status === 'failed') states[p.phase] = 'failed';
      else if (p.status === 'running') states[p.phase] = 'active';
      else states[p.phase] = 'pending';
    });
    if (wsRawStatus === 'CLARIFY' || wsRawStatus === 'HUMAN_REVIEW') {
      if (currentPhase) states[currentPhase] = 'needs_input';
    }
    return states;
  }, [phaseHistory, wsRawStatus, currentPhase]);

  // Honest generating checklist — same data as the rail (real phase entries +
  // durations), rendered by pipeline/GeneratingPlaceholder.
  const generatingStages = React.useMemo(() => {
    const byPhase = new Map(phaseHistory.map((entry) => [entry.phase, entry]));
    return pipelinePhaseOrder
      .filter((phase) => byPhase.has(phase))
      .map((phase) => ({
        label: PHASE_LABELS[phase] ?? phase,
        state: railPhaseStates[phase] ?? ('pending' as const),
        durationMs: byPhase.get(phase)?.duration,
      }));
  }, [phaseHistory, railPhaseStates]);

  // Verbatim failure detail for the recovery block: last errored validation
  // log, falling back to the error string captured at generation time.
  const lastErrorDetail = React.useMemo(() => {
    const failed = [...validationLogs].reverse().find((log) => log.status === 'error');
    return failed?.message || errorMessage || null;
  }, [validationLogs, errorMessage]);

  // Recovery affordances for the failure state.
  const aiBarRef = useRef<HTMLDivElement | null>(null);
  const agentLogRef = useRef<HTMLDivElement | null>(null);

  // =========================================================================
  // T9 (IDE Pro) — integration wiring. Everything below composes EXISTING
  // components/flows; no execution logic is owned here beyond routing.
  // =========================================================================

  /** Stable callback identity — MonacoWorkspacePanel re-projects run state on
   *  every change, so an inline lambda would loop its egress effect. */
  const handleRunbarStateChange = useCallback((state: PanelRunState) => {
    setRunbarState(state);
  }, []);

  /** Scoped-panel/⌘K stage action → the panel's imperative run-stage seam.
   *  T5: optional `tool` qualifies the track; gate stages need NO special host
   *  handling — the panel's nonce effect opens the Sim/CmApplyConfirmModal. */
  const handleRunStage = useCallback((stageId: string, tool?: string) => {
    setRunStageRequest((prev) => ({ stageId, tool, nonce: (prev?.nonce ?? 0) + 1 }));
  }, []);

  // ---- T5 derived directory model (pure over generatedCode + CM election) --
  const dirModel = useMemo(
    () => deriveDirectoryModel(generatedCode ?? [], projectCmTool),
    [generatedCode, projectCmTool],
  );

  /** Per-dir derived track state — catalog stages × the panel's tracks egress. */
  const trackStateByDir = useMemo(() => {
    const out: Record<string, TrackState | null> = {};
    for (const entry of dirModel) {
      out[entry.dir] = entry.track
        ? deriveTrackState(entry.track, getPipeline(entry.track), runbarState?.tracks ?? {})
        : null;
    }
    return out;
  }, [dirModel, runbarState]);

  /** Condensed badge per dir (ready/gate/done/wait) for the DirectoryTree. */
  const dirBadges = useMemo(() => {
    const out: Record<string, DirBadge> = {};
    for (const entry of dirModel) {
      const st = trackStateByDir[entry.dir];
      if (st) out[entry.dir] = deriveDirBadge(st);
    }
    return out;
  }, [dirModel, trackStateByDir]);

  /** T5 tagged console feed for the scoped pipeline panel — validationLogs
   *  (addLog/onAddLog entries) + raw wsLogs, deduped, capped at 500 lines so
   *  a long session cannot grow renders unboundedly. Unattributed stages
   *  fall to 'sys'; '$ '-prefixed echoes render as kind 'cmd'. */
  const consoleLines = useMemo<ConsoleLine[]>(() => {
    const CAP = 500;
    const toLine = (entry: { stage?: unknown; status?: unknown; message?: unknown }): ConsoleLine | null => {
      const message = typeof entry.message === 'string' ? entry.message : String(entry.message ?? '');
      const stage = typeof entry.stage === 'string' ? entry.stage : '';
      if (!message && !stage) return null;
      const status = typeof entry.status === 'string' ? entry.status : '';
      const kind: ConsoleLine['kind'] =
        message.startsWith('$ ') ? 'cmd'
        : status === 'success' ? 'ok'
        : status === 'error' ? 'err'
        : status === 'retrying' ? 'warn'
        : undefined;
      // ToolId → ConsoleTag: 'opentofu' renders as the 'tofu' tag pill.
      const track = attributeStageToTrack(stage, projectCmTool);
      const tag: ConsoleLine['tag'] =
        track === null ? 'sys' : track === 'opentofu' ? 'tofu' : track;
      return { tag, text: stage ? `${stage}: ${message}` : message, kind };
    };
    const lines: ConsoleLine[] = [];
    const seen = new Set<string>();
    for (const entry of [...validationLogs, ...wsLogs]) {
      const line = toLine(entry);
      if (!line) continue;
      const key = `${(entry as { timestamp?: unknown }).timestamp ?? ''}|${line.tag}|${line.text}`;
      if (seen.has(key)) continue;
      seen.add(key);
      lines.push(line);
    }
    return lines.slice(-CAP);
  }, [validationLogs, wsLogs, projectCmTool]);

  /** T5 default selection — first dir when files land; a no-op once the user
   *  has already selected a directory (keyed on the derived dir model, which
   *  tracks generatedCode deliveries). */
  useEffect(() => {
    if (selectedDir !== null || dirModel.length === 0) return;
    const first = dirModel[0];
    setSelectedDir(first.dir);
    const remembered = activeFileByDir[first.dir];
    const file = first.files.find((f) => f.name === remembered) ?? first.files[0] ?? null;
    if (file) {
      setActiveFileByDir((prev) => ({ ...prev, [first.dir]: file.name }));
      setSelectedFile((prev) => prev ?? file);
    }
  }, [dirModel, selectedDir, activeFileByDir]);

  /** T5 dir selection — sets scope + ensures an active file (remembered or first). */
  const handleSelectDir = useCallback((entry: DirectoryModel) => {
    setSelectedDir(entry.dir);
    const remembered = activeFileByDir[entry.dir];
    const file = entry.files.find((f) => f.name === remembered) ?? entry.files[0] ?? null;
    if (file) {
      setSelectedFile(file);
      setActiveFileByDir((prev) => ({ ...prev, [entry.dir]: file.name }));
    } else {
      setSelectedFile(null);
    }
  }, [activeFileByDir]);

  /** T5 file selection inside the scoped view (tabs / tree rows). */
  const handleSelectFile = useCallback((file: GeneratedFile) => {
    setSelectedFile(file);
    const dir = dirModel.find((d) => d.files.some((f) => f.name === file.name))?.dir ?? selectedDir;
    if (dir) setActiveFileByDir((prev) => ({ ...prev, [dir]: file.name }));
  }, [dirModel, selectedDir]);

  /** Security/Problems go-to-line → the panel's imperative reveal seam.
   *  T5 reveal sync: also move the scoped view to the dir containing the file. */
  const handleRevealLine = useCallback((file: string, line: number) => {
    if (!file) return;
    setRevealTarget((prev) => ({ file, line, nonce: (prev?.nonce ?? 0) + 1 }));
    const entry = dirModel.find((d) => d.files.some((f) => f.name === file));
    if (entry) {
      setSelectedDir(entry.dir);
      const match = entry.files.find((f) => f.name === file) ?? null;
      if (match) {
        setSelectedFile(match);
        setActiveFileByDir((prev) => ({ ...prev, [entry.dir]: file }));
      }
    }
  }, [dirModel]);

  /**
   * Security scan consumer for POST /api/tofu/<sid>/security. The backend is
   * the single source of truth (checkov + trivy over the session sandbox);
   * this only triggers it and normalises the delivered findings through the
   * SHARED shape used by ui/diagnosticsMarkers.ts. Honesty rule #6: a 501
   * (`SECURITY_STAGE_DISABLED`) flips the honest "scanning disabled" state —
   * never fake findings.
   */
  const runSecurityScan = useCallback(async () => {
    const sessionId = jobId || lastCompletedJobId;
    if (!sessionId) {
      toast.error('No active session to scan.');
      return;
    }
    setLocalScanStatus('running');
    addLog({ stage: 'security', status: 'running', message: `Running security scan for session ${sessionId}…` });
    try {
      const token = localStorage.getItem('iacgenie_token');
      const res = await fetch(`/api/tofu/${sessionId}/security`, {
        method: 'POST',
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
      if (res.status === 501) {
        setSecurityDisabled(true);
        setLocalScanStatus('off');
        addLog({ stage: 'security', status: 'error', message: 'Security scanning disabled (GEN_SECURITY_STAGE).' });
        return;
      }
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const body = (await res.json()) as Record<string, unknown>;
      const verdict = String(body.verdict ?? '').toLowerCase();
      const rawFindings = Array.isArray(body.findings) ? body.findings : [];
      const findings = rawFindings.filter(
        (entry): entry is SecurityFinding => !!entry && typeof entry === 'object',
      );
      setSecurityFindings(findings);
      // A stale stage re-run invalidates earlier findings (same discipline as
      // the panel's Problems feed) — clears session-local ignores too.
      setIgnoredSecurityKeys(new Set());
      if (verdict === 'fail') {
        setLocalScanStatus('fail');
      } else {
        setLocalScanStatus('pass');
      }
      addLog({
        stage: 'security',
        status: verdict === 'fail' ? 'error' : 'success',
        message: `Security scan ${verdict || 'complete'} — ${findings.length} finding(s).` +
          (typeof body.warning === 'string' && body.warning ? ` ${body.warning}` : ''),
      });
    } catch (err: any) {
      setLocalScanStatus('idle');
      addLog({ stage: 'security', status: 'error', message: `Security scan failed: ${err?.message || 'unknown error'}` });
      toast.error(`Security scan failed: ${err?.message || 'unknown error'}`);
    }
  }, [jobId, lastCompletedJobId, addLog]);

  /** Security findings that survive the session-local ignore set (R5). */
  const visibleSecurityFindings = useMemo(
    () => securityFindings.filter((finding) => !ignoredSecurityKeys.has(securityFindingKey(finding))),
    [securityFindings, ignoredSecurityKeys],
  );

  /** Shared diagnostics mapper — the Problems pane never grows a second feed. */
  const securityProblems = useMemo(
    () => securityFindingsToProblems(visibleSecurityFindings),
    [visibleSecurityFindings],
  );

  /** Effective scan pill: local trigger wins while it speaks; otherwise the
   *  panel's projected tofu `security` stage status. */
  const effectiveScanStatus: ScanStatus =
    localScanStatus !== 'idle' ? localScanStatus : (runbarState?.scanStatus ?? 'idle');

  /** R5 — toggle one finding's session-local ignore. */
  const handleIgnoreSecurityFinding = useCallback((key: string) => {
    setIgnoredSecurityKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  /**
   * "Fix with AI" for one security finding — the SAME remediation flow the
   * editor panel drives (createSecurityFixProposal over services/remediationService).
   * NOTE (plan drift): `handleFixSecurityProblems` lives INSIDE
   * MonacoWorkspacePanel and is not exposed via props; the panel is
   * DO-NOT-EDIT, so this composition-side handler mirrors its service call
   * instead of re-using the internal closure.
   */
  const handleFixSecurityFinding = useCallback(async (finding: SecurityFinding) => {
    const sessionId = jobId || lastCompletedJobId;
    if (!currentProjectId || !sessionId) {
      toast.error('No project/session available to commission a fix.');
      return;
    }
    const files = (generatedCode ?? [])
      .filter((file) => finding.file && file.name === finding.file)
      .map((file) => ({ path: file.name, content: file.content }));
    try {
      const proposal = await createSecurityFixProposal({
        project_id: currentProjectId,
        source_session_id: sessionId,
        findings: [finding],
        files,
      });
      setRemediationProposals((prev) => [proposal, ...prev]);
      addLog({
        stage: 'security',
        status: 'running',
        message: `AI remediation proposal drafted (${proposal.title || finding.check_id}) — review it in the AI Assistant panel.`,
      });
      setActivePanel('ai');
    } catch (err: any) {
      addLog({ stage: 'security', status: 'error', message: `Could not commission a fix: ${err?.message || 'unknown error'}` });
      toast.error(`Could not commission a fix: ${err?.message || 'unknown error'}`);
    }
  }, [jobId, lastCompletedJobId, currentProjectId, generatedCode, addLog]);

  /** Remediation proposals are guarded-loop rows: approve/reject via the
   *  EXISTING services. Stage-fix rail chips carry no hunks and their accept
   *  flow lives inside the editor panel — honestly refused here. */
  const handleAcceptAiProposal = useCallback(async (proposal: AiPatchProposal) => {
    if (!('diff_files' in proposal)) {
      toast('Stage-fix patches are applied from the editor panel — nothing was changed here.', { icon: 'ℹ️' });
      return;
    }
    try {
      await approveProposal(proposal.id);
      setRemediationProposals((prev) => prev.filter((row) => row.id !== proposal.id));
      addLog({ stage: 'security', status: 'success', message: `Remediation proposal ${proposal.id} approved.` });
    } catch (err: any) {
      toast.error(`Approve failed: ${err?.message || 'unknown error'}`);
    }
  }, [addLog]);

  const handleRejectAiProposal = useCallback(async (proposal: AiPatchProposal, reason?: string) => {
    if (!('diff_files' in proposal)) {
      toast('Stage-fix patches are dismissed from the editor panel.', { icon: 'ℹ️' });
      return;
    }
    try {
      await rejectProposal(proposal.id, reason);
      setRemediationProposals((prev) => prev.filter((row) => row.id !== proposal.id));
      addLog({ stage: 'security', status: 'success', message: `Remediation proposal ${proposal.id} rejected.` });
    } catch (err: any) {
      toast.error(`Reject failed: ${err?.message || 'unknown error'}`);
    }
  }, [addLog]);

  /** Route one ⌘K palette command (T7 event bridge, plan decision R3). */
  useEffect(() => {
    const onIdeCommand = (event: Event) => {
      const detail = (event as CustomEvent).detail as { commandId?: unknown } | undefined;
      const commandId = typeof detail?.commandId === 'string' ? detail.commandId : '';
      if (!commandId) return;
      if (commandId.startsWith('panel:')) {
        const id = commandId.slice('panel:'.length);
        if (id === 'explorer' || id === 'search' || id === 'scm' || id === 'problems' || id === 'security' || id === 'ai') {
          setActivePanel(id);
        }
        return;
      }
      if (commandId === 'view:toggle-terminal') {
        setDockVisible((visible) => !visible);
        return;
      }
      if (commandId.startsWith('stage:')) {
        // Canonical id shape: stage:<tool>:<stageId> (see CommandPalette RUN_STAGE_COMMANDS).
        // T5: the middle segment qualifies the target track for the run seam.
        const parts = commandId.split(':');
        const stageId = parts.pop() ?? '';
        const tool = parts.length >= 2 ? parts[parts.length - 1] : undefined;
        if (stageId) handleRunStage(stageId, tool);
        return;
      }
      if (commandId === 'scan:security') {
        setActivePanel('security');
        void runSecurityScan();
        return;
      }
      if (commandId === 'git:commit') {
        setActivePanel('scm');
        return;
      }
      if (commandId === 'tofu:approve-apply') {
        setDeployConfirmOpen(true);
      }
    };
    window.addEventListener('iacgenie:ide-command', onIdeCommand as EventListener);
    return () => window.removeEventListener('iacgenie:ide-command', onIdeCommand as EventListener);
  }, [runSecurityScan, handleRunStage]);

  /** Shared AI ask path — SAME iterate/prompt flow the legacy rail uses. */
  const handleAiAsk = useCallback((promptText: string) => {
    setRailMessages((m) => [...m, { id: `rail-${++railMsgSeq}`, role: 'user', text: promptText }]);
    handleIterate(promptText);
    setRailMessages((m) => [...m, { id: `rail-${++railMsgSeq}`, role: 'system', text: 'Request sent to the AI pipeline — watch the Logs tab for progress.' }]);
  }, [handleIterate]);

  /** Activity-bar catalog (order per plan T9). */
  const ideActivityItems = [
    { id: 'explorer', icon: <Files size={18} />, label: 'Explorer' },
    { id: 'search', icon: <Search size={18} />, label: 'Search' },
    { id: 'scm', icon: <GitBranch size={18} />, label: 'Source Control' },
    {
      id: 'problems',
      icon: <CircleAlert size={18} />,
      label: 'Problems',
      badge: securityProblems.length > 0 ? securityProblems.length : undefined,
    },
    {
      id: 'security',
      icon: <ShieldCheck size={18} />,
      label: 'Security',
      badge: visibleSecurityFindings.length > 0 ? visibleSecurityFindings.length : undefined,
    },
    { id: 'ai', icon: <Sparkles size={18} />, label: 'AI Assistant' },
  ];

  /** sidebarPanel slot content, selected by activePanel. */
  const ideSidebarPanel = (() => {
    switch (activePanel) {
      case 'search':
        return (
          <SearchSidebar
            files={generatedCode}
            onPick={(file, line) => {
              setSelectedFile(file);
              if (line != null) handleRevealLine(file.name, line);
            }}
          />
        );
      case 'scm':
        return (
          <ScmPanel
            projectId={currentProjectId ?? undefined}
            onCommitted={() =>
              addLog({ stage: 'git', status: 'success', message: 'Committed via Source Control panel.' })
            }
          />
        );
      case 'problems':
        return (
          <ProblemsPane
            problems={securityProblems}
            open
            onToggle={() => setActivePanel('explorer')}
            onJump={(problem) => {
              if (problem.file) handleRevealLine(problem.file, problem.line ?? 1);
            }}
            onFixProblem={(problem) => {
              const match = securityFindings.find(
                (finding) =>
                  finding.file === problem.file &&
                  (finding.line ?? 1) === (problem.line ?? 1) &&
                  finding.message === problem.message,
              );
              if (match) void handleFixSecurityFinding(match);
            }}
            onFixGroup={(_group, groupProblems) => {
              for (const problem of groupProblems) {
                const match = securityFindings.find(
                  (finding) =>
                    finding.file === problem.file &&
                    (finding.line ?? 1) === (problem.line ?? 1) &&
                    finding.message === problem.message,
                );
                if (match) void handleFixSecurityFinding(match);
              }
            }}
          />
        );
      case 'security':
        return (
          <SecurityPanel
            findings={visibleSecurityFindings}
            onFix={(finding) => void handleFixSecurityFinding(finding)}
            onGoToLine={(finding) => {
              if (finding.file) handleRevealLine(finding.file, finding.line ?? 1);
            }}
            ignoredKeys={ignoredSecurityKeys}
            onIgnore={handleIgnoreSecurityFinding}
            scanStatus={effectiveScanStatus}
            disabled={securityDisabled}
          />
        );
      case 'ai':
        return (
          <AiAssistantPanel
            conversation={railMessages}
            proposals={remediationProposals}
            stageFixProposals={stageFixProposals}
            onAsk={handleAiAsk}
            onAccept={(proposal) => void handleAcceptAiProposal(proposal)}
            onReject={(proposal, reason) => void handleRejectAiProposal(proposal, reason)}
            askDisabled={generationStatus === 'running' || isLoading}
            className="flex-1 min-h-0"
          />
        );
      case 'explorer':
      default:
        // T5 — directory-scoped tree replaces the flat lane-grouped FileTree.
        return (
          <DirectoryTree
            dirs={dirModel}
            badges={dirBadges}
            selectedDir={selectedDir}
            selectedFile={selectedDir != null ? activeFileByDir[selectedDir] ?? null : null}
            onSelectDir={handleSelectDir}
            onSelectFile={handleSelectFile}
          />
        );
    }
  })();

  // F2 (kanban t_4eddb739) — React #310 fix: this early return MUST sit below
  // every hook in the component body. It used to live above the rail/stage
  // useMemo block; on the first authenticated load the project store had not
  // hydrated yet, so currentProjectId was null and the component returned with
  // fewer hooks than a later render executed → "Rendered more hooks than during
  // the previous render". All memos below are pure derivations over state that
  // exists regardless of project selection (projectCmTool fails open to 'none'
  // by design), so evaluating them pre-return is side-effect free.
  if (!currentProjectId) {
    return (
      <div className="space-y-8">
        <div>
          <h1 className="text-3xl font-bold text-gray-900">Generator</h1>
          <p className="mt-1 text-gray-600">No project selected.</p>
        </div>
        <div className="p-6 border-brand-primary/20 bg-brand-primary/5 rounded-lg text-center">
          <h4 className="font-semibold text-brand-primary mb-2">No Project Selected</h4>
          <p className="text-sm text-brand-primary/80 mb-4">Please create a new project or select an existing one to use the generator.</p>
          <Button 
            variant="primary" 
            size="sm"
            onClick={() => useAppStore.getState().navigate('settings')}
          >
            Go to Project Settings
          </Button>
        </div>
      </div>
    );
  }

  const handleIterateFocus = () => {
    const node = aiBarRef.current;
    if (!node) return;
    node.scrollIntoView({ behavior: 'smooth', block: 'center' });
    (node.querySelector('input') as HTMLInputElement | null)?.focus();
  };

  const handleViewReasoningStream = () => {
    agentLogRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  };

  // T4 — derive ONE stage, evaluated top-down, first match wins, off
  // EXISTING state only. Branch on `jobId` first: results/landing only occur
  // while the job id is null (completion/failure null it), while
  // clarifying/review/generating require a live session. The `generating`
  // catch-all guarantees a jobId-owned screen is never blank.
  let stage: 'landing' | 'clarifying' | 'review' | 'generating' | 'results';
  if (jobId) {
    if (approvedJobId === jobId) {
      // BUG 6 — optimistic exit: approve resolved, leave the review screen now.
      stage = 'generating';
    } else if (clarifyQuestions.length > 0 && (wsRawStatus === 'CLARIFY' || wsRawStatus === 'HUMAN_REVIEW')) {
      stage = 'clarifying';
    } else if (
      awaitingClarify &&
      (wsRawStatus === 'IDLE' || wsRawStatus === 'PENDING' || wsRawStatus === '' || wsRawStatus === 'CLARIFY')
    ) {
      // BUG 1 — fresh submission: the clarification window owns the screen
      // from the first paint (its "Thinking…" state) until the first question.
      stage = 'clarifying';
    } else if (wsRawStatus === 'HUMAN_REVIEW' && clarifyQuestions.length === 0) {
      stage = 'review';
    } else {
      stage = 'generating';
    }
  } else {
    stage = generationStatus === 'completed' ? 'results' : 'landing';
  }

  // Terminal dock: expanded by default ONLY while generating; an explicit user
  // toggle (terminalOverride) wins over the stage default.
  const terminalOpen = terminalOverride ?? (stage === 'generating');

  // Mirrors handleGenerate's lookup so PromptCanvas can persist modelConfigId.
  const selectedCfg = modelConfigs.find(cfg => (cfg.model_name || (cfg as any).model) === model);

  // ---------------------------------------------------------------------
  // AI Infra IDE v2 shell wiring (approved mock:
  // ~/.hermes/cache/scratch/iacgenie-monaco-ai-ide-v2.html). The mock's
  // header#topbar + aside#aiPanel were never assembled into the live
  // generator — this is the missing "modern Monaco editor" chrome. Every
  // control is live: CLOUD segment flips the generator provider (next run),
  // CONFIG segment opens Settings → CM, model chip is informational, theme
  // toggle is the shared P3b ThemeToggle. The AI rail's Ask box routes into
  // the SAME iterate flow as the prompt bar (handleIterate); its CONVERSATION
  // list shows the user ask plus an honest system notice (progress lives in
  // the Logs dock) — nothing fabricated.
  // ---------------------------------------------------------------------
  // T5 — scoped-view derivations for the main mount. Plain consts (NOT hooks)
  // — safe below the F2 early return.
  const selectedDirEntry = selectedDir != null ? dirModel.find((d) => d.dir === selectedDir) ?? null : null;
  const selectedActiveFileName = selectedDir != null ? activeFileByDir[selectedDir] ?? null : null;
  const selectedTrackState: TrackState =
    (selectedDir != null ? trackStateByDir[selectedDir] : undefined) ?? { kind: 'done' };
  const selectedTrackStages = selectedDirEntry?.track ? getPipeline(selectedDirEntry.track) : [];
  const selectedToolStates =
    (selectedDirEntry?.track ? runbarState?.tracks?.[selectedDirEntry.track] : undefined) ?? {};
  const scopedProgress = {
    done: selectedTrackStages.filter((s) => selectedToolStates[s.id]?.status === 'success').length,
    total: selectedTrackStages.length,
  };

  const ideTopBarProps = {
    projectName: currentProject?.name,
    jobId: jobId || lastCompletedJobId || undefined,
    provider: String(provider || '').toUpperCase(),
    // T4 (migration 060): CLOUD/CONFIG are write-through selectors now — the
    // elections persist on the project row (optimistic flip + revert-on-failure
    // lives inside IdeTopBar; setProjectCloudProvider seeds generatorConfig.provider
    // on success so the next run uses the elected provider immediately).
    projectId: currentProject?.id,
    hasLiveSession: generationStatus === 'running' || Boolean(wsConnected),
    cmTool: projectCmTool,
    modelName: model,
  };
  const ideSidePanelProps = {
    stageFixProposals,
    ctxChips: [
      selectedFile?.name,
      String(provider || '').toUpperCase(),
      projectCmTool && projectCmTool !== 'none' ? projectCmTool : undefined,
      stage,
    ].filter(Boolean) as string[],
    conversation: railMessages,
    planSummary: railPlanSummary,
    onAsk: handleAiAsk,
    askDisabled: generationStatus === 'running' || isLoading,
  };

  return (
    <div className="space-y-6 pb-32">
      {stage === 'results' ? (
        /* FULL-WIDTH payoff screen — editor + chat bar + success banner +
           deploy confirm, de-split from the old 60/40 layout. */
        <div className="w-full space-y-6">
          {/* Monaco Editor Workspace */}
          {generatedCode && generatedCode.length > 0 && (
            <motion.div
              layout
              key="workspace"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              className="relative flex-1 min-h-0 w-full"
            >
              {/* T2 — language override popover anchored above the statusbar. */}
              {langMenuOpen && (
                <div
                  role="menu"
                  data-testid="ide-language-menu"
                  aria-label="Language mode"
                  className="absolute bottom-7 right-3 z-50 max-h-64 overflow-y-auto rounded-md border py-1 shadow-lg text-[11px] font-mono"
                  style={{
                    background: 'var(--theme-panel2)',
                    borderColor: 'var(--theme-line2)',
                    color: 'var(--theme-tx)',
                  }}
                >
                  <button
                    role="menuitem"
                    onClick={() => { setLanguageOverride(null); setLangMenuOpen(false); }}
                    className="block w-full text-left px-3 py-1 hover:bg-slate-500/10"
                    style={{ color: 'var(--theme-tx2)' }}
                  >
                    Auto (detect)
                  </button>
                  {LANGUAGES_FOR_OVERRIDE.map((lang) => (
                    <button
                      key={lang}
                      role="menuitem"
                      onClick={() => { setLanguageOverride(lang); setLangMenuOpen(false); }}
                      className={`block w-full text-left px-3 py-1 hover:bg-slate-500/10 ${
                        languageOverride === lang ? 'font-semibold' : ''
                      }`}
                      style={languageOverride === lang ? { color: 'var(--theme-ai)' } : { color: 'var(--theme-tx2)' }}
                    >
                      {lang}
                    </button>
                  ))}
                </div>
              )}
              <IdeWorkspaceShell
                className="h-full w-full rounded-2xl border border-slate-200 dark:border-slate-800 shadow-sm"
                topBar={ideTopBarProps}
                sidePanel={ideSidePanelProps}
                // ---- T9 (IDE Pro): shell-owned chrome — MAIN mount ONLY (R7).
                // The two compact mounts below deliberately keep legacy
                // internal chrome and NO activity bar/Runbar/dock.
                activityBar={{
                  items: ideActivityItems,
                  activeId: activePanel,
                  onSelect: (id) => setActivePanel(id as typeof activePanel),
                }}
                sidebarPanel={ideSidebarPanel}
                bottomDock={dockVisible ? {
                  tabs: [
                    { id: 'terminal', label: 'Terminal' },
                    { id: 'problems', label: 'Problems' },
                    { id: 'security', label: 'Security' },
                    { id: 'output', label: 'Output' },
                  ],
                  activeTab: dockTab,
                  onTabChange: setDockTab,
                  children: (
                    <div data-testid="ide-dock-body" className="h-full min-h-0 overflow-auto p-2 font-mono text-[11px]" style={{ color: 'var(--theme-tx2)' }}>
                      {dockTab === 0 && (
                        <ul data-testid="dock-terminal-pane" className="flex flex-col gap-0.5">
                          {validationLogs.length === 0 && (
                            <li style={{ color: 'var(--theme-tx4)' }}>No log output yet.</li>
                          )}
                          {validationLogs.map((log, index) => (
                            <li key={`${log.timestamp}-${index}`} data-testid="dock-log-row">
                              <span style={{ color: 'var(--theme-tx4)' }}>{log.timestamp}</span>{' '}
                              <span>[{log.stage}/{log.status}]</span> {log.message}
                            </li>
                          ))}
                        </ul>
                      )}
                      {dockTab === 1 && (
                        <div data-testid="dock-problems-pane" className="flex flex-col gap-0.5">
                          {securityProblems.length === 0 ? (
                            <span style={{ color: 'var(--theme-tx4)' }}>No problems reported.</span>
                          ) : (
                            securityProblems.map((problem, index) => (
                              <button
                                key={`${problem.file ?? 'nofile'}:${problem.line ?? 0}:${index}`}
                                type="button"
                                className="text-left hover:underline"
                                onClick={() => {
                                  if (problem.file) handleRevealLine(problem.file, problem.line ?? 1);
                                }}
                              >
                                {problem.severity}: {problem.file ?? '—'}{problem.line != null ? `:${problem.line}` : ''} — {problem.message}
                              </button>
                            ))
                          )}
                        </div>
                      )}
                      {dockTab === 2 && (
                        <div data-testid="dock-security-pane" className="flex items-center gap-3">
                          <span>scan: {effectiveScanStatus}</span>
                          <span>{visibleSecurityFindings.length} finding(s){ignoredSecurityKeys.size > 0 ? ` (${ignoredSecurityKeys.size} hidden this session)` : ''}</span>
                          <button
                            type="button"
                            className="underline"
                            onClick={() => { setActivePanel('security'); void runSecurityScan(); }}
                          >
                            Run security scan
                          </button>
                        </div>
                      )}
                      {dockTab === 3 && (
                        <pre data-testid="dock-output-pane" className="whitespace-pre-wrap">{wsLogs.map((log: any) => String(log?.message ?? log?.stage ?? '')).join('\n')}</pre>
                      )}
                    </div>
                  ),
                } : undefined}
                statusBar={{
                  connection: wsStatus === 'connected' ? 'connected' : wsStatus === 'pending' ? 'connecting' : 'offline',
                  activeFile: selectedFile?.name,
                  language: languageOverride ?? detectedLanguage,
                  onLanguageClick: () => setLangMenuOpen(true),
                  stage: currentPhase || undefined,
                  status: generationStatus === 'running' ? 'running' : generationStatus === 'completed' ? 'success' : generationStatus === 'failed' ? 'error' : 'idle',
                }}
              >
              {/* T5 — scoped tab bar: one tab per generated file INSIDE the
                  selected directory (labels prefixed, e.g. 'tofu/main.tf'). */}
              {selectedDirEntry && (
                <ScopedTabBar
                  dir={selectedDirEntry.dir}
                  files={selectedDirEntry.files}
                  activeFile={selectedActiveFileName}
                  onSelect={handleSelectFile}
                />
              )}
              <React.Suspense fallback={<div className="flex-1 flex items-center justify-center p-8"><span className="text-sm text-slate-500">Loading editor…</span></div>}>
                <MonacoWorkspacePanel
                  className="flex-1 min-h-0"
                  files={generatedCode}
                  selectedFile={selectedFile}
                  onFileSelect={handleSelectFile}
                  // GT-3 session-binding note: `jobId` IS the tofu workspace/session id;
                  // after completion it is carried forward via `lastCompletedJobId` so
                  // the panel keeps talking to /api/tofu/<sid>/* for the same session.
                  workspaceId={jobId || lastCompletedJobId || undefined}
                  projectId={currentProjectId}
                  cmTool={projectCmTool}
                  languageOverride={languageOverride}
                  onResolvedLanguage={setDetectedLanguage}
                  onAddLog={addLog}
                  // T8 — stage-fix loop chips feed the AiSidePanel rail.
                  onStageFixProposalsChange={setStageFixProposals}
                  // T10 — plan summary chips feed the AiSidePanel rail.
                  onPlanSummaryChange={setRailPlanSummary}
                  // T6 — "Deploy…" now lives in the ribbon overflow menu; the
                  // filled banner button moved out, this opens its confirm panel.
                  onRequestDeploy={() => setDeployConfirmOpen(true)}
                  // GT-3 closes the spec-section-7 gap: name the failing stage so the
                  // repair prompt carries stage context (AiChatPromptBar pre-fill ->
                  // handleIterate). Now the SECONDARY chat escape hatch ("Open in
                  // chat") — the primary "Fix with AI" drives the review loop.
                  onFixWithAi={(stageId, errorLog) => {
                    const knownStage = stageId as keyof typeof LABELS;
                    const label = (LABELS[knownStage] ?? stageId).toLowerCase();
                    setPromptValue(`Fix the OpenTofu ${label} error in ${selectedFile?.name || 'active file'}:

${errorLog}`);
                  }}
                  gitRepos={gitRepos}
                  // ---- T9 (IDE Pro): external chrome + imperative seams.
                  // Values only — the panel internals stay untouched (DO-NOT-EDIT).
                  revealTarget={revealTarget ?? undefined}
                  runStageRequest={runStageRequest ?? undefined}
                  onRunbarStateChange={handleRunbarStateChange}
                />
              </React.Suspense>
              {/* T5 — scoped pipeline panel: the ONE-button NextAction + tagged
                  console for the selected directory. Fixed-height shrink-0
                  band; the editor (flex-1 min-h-0) absorbs the difference and
                  the shell keeps short containers usable per its squeeze note.
                  Gate stages ride the panel's existing confirm modals — no
                  special host handling here. */}
              {selectedDirEntry && (
                <div
                  data-testid="scoped-pipeline-panel-slot"
                  className="shrink-0 h-[226px] min-h-[160px] flex flex-col overflow-hidden [&>*]:flex-1 [&>*]:min-h-0"
                >
                  <ScopedPipelinePanel
                    dirLabel={selectedDirEntry.dir}
                    progress={scopedProgress}
                    state={selectedTrackState}
                    onAct={(stage) => handleRunStage(stage.id, stage.tool)}
                    consoleLines={consoleLines}
                    trackNull={selectedDirEntry.track === null}
                    stages={selectedDirEntry.track ? getPipeline(selectedDirEntry.track) : undefined}
                  />
                </div>
              )}
              </IdeWorkspaceShell>
            </motion.div>
          )}
          {/* AI Chat Prompt Bar */}
          {generatedCode && generatedCode.length > 0 && (
            <motion.div
              layout
              ref={aiBarRef}
              key="ai-prompt-bar"
              initial={{ opacity: 0, y: 10 }}
              animate={{ opacity: 1, y: 0 }}
              className="w-full"
            >
              <AiChatPromptBar
                value={promptValue}
                onChange={setPromptValue}
                onSubmit={(prompt) => {
                  handleIterate(prompt);
                  setPromptValue('');
                }}
                isDisabled={generationStatus === 'running' || isLoading}
                isLoading={isLoading}
                slashCommands={IDE_SLASH_COMMANDS}
              />
            </motion.div>
          )}
          {/* Success banner + metadata */}
          {generationStatus === 'completed' && generatedCode && (
            <motion.div
              layout
              key="success-banner"
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              className="w-full"
            >
              <div className="mt-6 rounded-2xl border border-green-200 dark:border-green-900 bg-green-50 dark:bg-green-950/40 p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
                <div className="flex items-center gap-4">
                  <div className="w-8 h-8 rounded-full bg-emerald-500 text-white flex items-center justify-center shrink-0">
                    <Check size={16} />
                  </div>
                  <div>
                    <h2 className="text-base font-bold text-green-950 dark:text-green-200">Generation Complete</h2>
                    <div className="mt-1.5 flex flex-wrap gap-1.5">
                      <span className="rounded-full bg-white/80 dark:bg-green-950 border border-green-200/60 dark:border-green-900 px-2.5 py-0.5 text-xs font-semibold text-green-700 dark:text-green-400">
                        {generatedCode.length} file{generatedCode.length !== 1 ? 's' : ''}
                      </span>
                      <span className="rounded-full bg-white/80 dark:bg-green-950 border border-green-200/60 dark:border-green-900 px-2.5 py-0.5 text-xs font-semibold text-green-700 dark:text-green-400">
                        {provider}
                      </span>
                      <span className="rounded-full bg-white/80 dark:bg-green-950 border border-green-200/60 dark:border-green-900 px-2.5 py-0.5 text-xs font-semibold text-green-700 dark:text-green-400">
                        {lastGenerationMetadata?.modelUsed || model}
                      </span>
                      {lastGenerationMetadata?.totalTokens !== undefined && lastGenerationMetadata.totalTokens > 0 && (
                        <span className="rounded-full bg-white/80 dark:bg-green-950 border border-green-200/60 dark:border-green-900 px-2.5 py-0.5 text-xs font-semibold text-green-700 dark:text-green-400">
                          {compactTokenCount(lastGenerationMetadata.totalTokens)} tokens
                        </span>
                      )}
                      {lastGenerationMetadata?.latencyMs !== undefined && lastGenerationMetadata.latencyMs > 0 && (
                        <span className="rounded-full bg-white/80 dark:bg-green-950 border border-green-200/60 dark:border-green-900 px-2.5 py-0.5 text-xs font-semibold text-green-700 dark:text-green-400">
                          {(lastGenerationMetadata.latencyMs / 1000).toFixed(1)}s
                        </span>
                      )}
                    </div>
                  </div>
                </div>
                <div className="flex items-center gap-2">
                  <Button variant="secondary" size="sm" onClick={handleDownloadZip}>
                    Download ZIP
                  </Button>
                  <button
                    type="button"
                    onClick={() => useAppStore.getState().navigate('deployments')}
                    className="text-[13px] font-medium text-slate-500 dark:text-slate-400 hover:text-brand-primary underline underline-offset-2 transition-colors"
                  >
                    View in Deployments
                  </button>
                </div>
              </div>
            </motion.div>
          )}
          {/* Deploy Now — inline confirmation pre-filled with this generation's
              artifacts (no standalone deployment-modal component exists yet). */}
          {deployConfirmOpen && generationStatus === 'completed' && (
            <div
              data-testid="deploy-confirm-panel"
              className="w-full rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 p-4 shadow-sm"
            >
              <h3 className="text-sm font-bold text-slate-900 dark:text-slate-50">
                Deploy this infrastructure?
              </h3>
              <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                {(generatedCode?.length ?? 0)} file{(generatedCode?.length ?? 0) !== 1 ? 's' : ''} • Provider: {String(provider)} • Model: {lastGenerationMetadata?.modelUsed || model}
              </p>
              <ul className="mt-2 max-h-24 overflow-y-auto list-disc pl-5 text-xs font-mono text-slate-600 dark:text-slate-300">
                {(generatedCode ?? []).map((file) => (
                  <li key={file.name}>{file.name}</li>
                ))}
              </ul>
              <div className="mt-3 flex items-center justify-end gap-2">
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={() => setDeployConfirmOpen(false)}
                  disabled={deploySubmitting}
                >
                  Cancel
                </Button>
                <Button
                  variant="primary"
                  size="sm"
                  onClick={() => { void handleConfirmDeploy(); }}
                  disabled={deploySubmitting}
                  className="bg-brand-primary hover:bg-brand-primary-hover text-white border-none shadow-sm"
                >
                  {deploySubmitting ? 'Deploying…' : 'Confirm'}
                </Button>
              </div>
            </div>
          )}
        </div>
      ) : (
        /* Centered single-column stage: clarifying / review / generating / landing. */
        <div className="min-h-[calc(100vh-14rem)] flex items-center justify-center">
          <div className="w-full max-w-3xl space-y-4">
            {stage === 'clarifying' && (
              <ConversationalClarifyAgent
                key="clarify"
                questions={clarifyQuestions}
                options={wsClarifyOptions}
                onSubmit={handleClarifySubmit}
                onCancel={handleClarifyCancel}
                isLoading={submittingClarification}
              />
            )}

            {stage === 'review' && (
              <>
                {/* P5.1: mixed-request election hint — legacy zero-diff: absent unless
                    the spec is composite, declares a CM tool, and the project default
                    is 'none'. Rendered ABOVE the unchanged review panel. */}
                {electionTool && (
                  <CmToolElectionHint
                    key="cm-election-hint"
                    declaredTool={electionTool}
                    canEdit={Boolean(currentProjectId) && hasProjectEditAccess(currentProjectId!)}
                    saving={electingCmTool}
                    onElect={(tool) => { void handleElectCmTool(tool); }}
                    onOpenSettings={() => useAppStore.getState().navigate('settings')}
                  />
                )}
                {/* Draft code stays visible through review when the REST fallback
                    already delivered files (F1 pin). */}
                {generatedCode && generatedCode.length > 0 && (
                  <IdeWorkspaceShell
                    className="h-[60vh] min-h-[320px] w-full rounded-2xl border border-slate-200 dark:border-slate-800 shadow-sm"
                    topBar={{ ...ideTopBarProps, compact: true }}
                  >
                    <React.Suspense fallback={<div className="flex-1 flex items-center justify-center p-8"><span className="text-sm text-slate-500">Loading editor…</span></div>}>
                      <MonacoWorkspacePanel
                        files={generatedCode}
                        selectedFile={selectedFile}
                        onFileSelect={setSelectedFile}
                        workspaceId={jobId || lastCompletedJobId || undefined}
                        projectId={currentProjectId}
                        cmTool={projectCmTool}
                        languageOverride={languageOverride}
                        onResolvedLanguage={setDetectedLanguage}
                        onAddLog={addLog}
                        onFixWithAi={(stageId, errorLog) => {
                          const knownStage = stageId as keyof typeof LABELS;
                          const label = (LABELS[knownStage] ?? stageId).toLowerCase();
                          setPromptValue(`Fix the OpenTofu ${label} error in ${selectedFile?.name || 'active file'}:

${errorLog}`);
                        }}
                        gitRepos={gitRepos}
                      />
                    </React.Suspense>
                  </IdeWorkspaceShell>
                )}
                {/* Human Review UI */}
                {/* F2: gated purely on the OBSERVED status — never on an effect-derived
                    flag, which is fatal when the frame precedes the subscription or
                    gets coalesced away (the review gate then never appeared). */}
                {wsRawStatus === 'HUMAN_REVIEW' && clarifyQuestions.length === 0 && pendingHumanGate !== 'plan_approval' && pendingHumanGate !== 'other' && (
                  <InlineReviewPanel
                    key="review"
                    onApprove={handleApproveResumption}
                    onAbort={handleAbortResumption}
                    isLoading={loadingApproval}
                    refinedSpec={refinedSpec}
                    diagram={diagramInfo}
                    sessionId={jobId!}
                    onReexported={() => { void fetchDiagram(jobId!); }}
                  />
                )}
                {/* Cards 5/6 — gate-aware siblings: the SPEC panel's
                    "Approve & Continue" would re-run the whole pipeline
                    forever when the pause is actually the PLAN-APPROVAL
                    gate; 'other' shows the raw escalation reason + retry. */}
                {wsRawStatus === 'HUMAN_REVIEW' && clarifyQuestions.length === 0 && pendingHumanGate === 'plan_approval' && (
                  <PlanApprovalPanel
                    key="plan-review"
                    sessionId={jobId!}
                    onApprove={handleApprovePlanGate}
                    onAbort={handleAbortResumption}
                    isLoading={loadingApproval}
                  />
                )}
                {wsRawStatus === 'HUMAN_REVIEW' && clarifyQuestions.length === 0 && pendingHumanGate === 'other' && (
                  <div
                    className="w-full max-w-3xl mx-auto rounded-2xl border border-amber-300 dark:border-amber-700 bg-amber-50 dark:bg-amber-900/20 p-5 space-y-3"
                    data-testid="escalation-panel"
                  >
                    <div className="flex items-center gap-2">
                      <AlertTriangle size={18} className="text-amber-600" />
                      <h3 className="text-base font-semibold text-slate-900 dark:text-slate-100">
                        Pipeline paused for human review
                      </h3>
                    </div>
                    <p className="text-sm text-amber-800 dark:text-amber-200" data-testid="escalation-reason">
                      {escalationReason || 'The pipeline paused without a recorded reason.'}
                    </p>
                    <div className="flex items-center gap-3 pt-1">
                      <Button variant="primary" size="sm" onClick={handleApproveResumption} disabled={loadingApproval}>
                        Retry Approve
                      </Button>
                      <Button variant="secondary" size="sm" onClick={handleAbortResumption} disabled={loadingApproval}>
                        Abort
                      </Button>
                    </div>
                  </div>
                )}
              </>
            )}

            {stage === 'generating' && (
              <>
                <GeneratingPlaceholder
                  stages={generatingStages}
                  elapsedMs={generationElapsedMs}
                />
                {/* sessionBinding pin: Monaco mounts ONLY once files exist — never a
                    NULL stub mid-run before the first delivery. */}
                {generatedCode && generatedCode.length > 0 && (
                  <IdeWorkspaceShell
                    className="h-[60vh] min-h-[320px] w-full rounded-2xl border border-slate-200 dark:border-slate-800 shadow-sm"
                    topBar={{ ...ideTopBarProps, compact: true }}
                  >
                    <React.Suspense fallback={<div className="flex-1 flex items-center justify-center p-8"><span className="text-sm text-slate-500">Loading editor…</span></div>}>
                      <MonacoWorkspacePanel
                        files={generatedCode}
                        selectedFile={selectedFile}
                        onFileSelect={setSelectedFile}
                        workspaceId={jobId || lastCompletedJobId || undefined}
                        projectId={currentProjectId}
                        cmTool={projectCmTool}
                        languageOverride={languageOverride}
                        onResolvedLanguage={setDetectedLanguage}
                        onAddLog={addLog}
                        onFixWithAi={(stageId, errorLog) => {
                          const knownStage = stageId as keyof typeof LABELS;
                          const label = (LABELS[knownStage] ?? stageId).toLowerCase();
                          setPromptValue(`Fix the OpenTofu ${label} error in ${selectedFile?.name || 'active file'}:

${errorLog}`);
                        }}
                        gitRepos={gitRepos}
                      />
                    </React.Suspense>
                  </IdeWorkspaceShell>
                )}
              </>
            )}

            {stage === 'landing' && (
              <>
                <PromptCanvas
                  prompt={prompt}
                  setPrompt={setPrompt}
                  model={model}
                  setModel={(val) => {
                    const cfg = modelConfigs.find(cfg => (cfg.model_name || (cfg as any).model) === val);
                    if (cfg) {
                      setGeneratorConfig({ model: val, provider: cfg.provider as any });
                    } else if (val === 'ollama-llama3' || val === 'ollama-mixtral') {
                      setGeneratorConfig({ model: val, provider: 'Ollama' as any });
                    } else {
                      setGeneratorConfig({ model: val });
                    }
                  }}
                  provider={provider}
                  setProvider={(val) => setGeneratorConfig({ provider: val as CloudProvider })}
                  onSubmit={requestGeneration}
                  isLoading={isLoading}
                  modelOptions={[
                    ...modelConfigs.map(cfg => {
                      const mName = cfg.model_name || (cfg as any).model;
                      return { value: mName, label: `${mName} (${cfg.provider})` };
                    }),
                    { value: 'ollama-llama3', label: 'Ollama Llama 3 (Local)' },
                    { value: 'ollama-mixtral', label: 'Ollama Mixtral (Local)' }
                  ]}
                  providerOptions={[
                    { value: CloudProvider.AWS, label: 'AWS' },
                    { value: CloudProvider.GCP, label: 'Google Cloud' },
                    { value: CloudProvider.AZURE, label: 'Azure' }
                  ]}
                  projectId={currentProjectId}
                  modelConfigId={selectedCfg?.id}
                  cmTool={projectCmTool}
                />
                {/* R4 — slim non-dismissible inline hint (was a dismissible banner). */}
                {!canGenerate && (
                  <div
                    role="status"
                    className="flex items-center gap-2 px-3 py-2 text-xs text-amber-700 dark:text-amber-300 bg-amber-50 dark:bg-amber-950/40 border border-amber-200 dark:border-amber-900 rounded-lg"
                  >
                    <AlertTriangle size={14} className="shrink-0 text-amber-500" />
                    <p className="flex-1 font-medium">
                      Model configuration required — configure an AI model or pick a local Ollama model to generate.
                    </p>
                    <button
                      type="button"
                      onClick={() => {
                        window.location.hash = 'model-config';
                        useAppStore.getState().navigate('settings');
                      }}
                      className="shrink-0 font-semibold text-brand-primary hover:underline"
                    >
                      Configure model
                    </button>
                  </div>
                )}
                {generationStatus === 'failed' && lastErrorDetail && (
                  <div className="rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 shadow-sm">
                    <div className="flex flex-col items-center justify-center text-slate-500 dark:text-slate-400 p-8 text-center overflow-auto">
                      <div className="w-16 h-16 bg-red-500/10 text-red-500 rounded-2xl flex items-center justify-center mb-4">
                        <CircleAlert size={20} className="text-red-500" />
                      </div>
                      <h2 className="text-lg font-bold text-slate-800 dark:text-slate-200">Generation Failed</h2>
                      <p className="mt-3 text-xs font-bold uppercase tracking-wide text-slate-400">Last error</p>
                      <div className="max-w-lg w-full mt-2 rounded-lg bg-slate-50 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 p-3 text-left font-mono text-xs leading-relaxed text-red-700 dark:text-red-400 max-h-28 overflow-auto whitespace-pre-wrap">
                        {lastErrorDetail}
                      </div>
                      <div className="mt-4 flex flex-wrap items-center justify-center gap-2">
                        <button
                          type="button"
                          onClick={requestGeneration}
                          className="h-9 px-4 rounded-lg bg-brand-primary hover:bg-brand-primary-hover text-white text-[13px] font-semibold shadow-sm transition-colors"
                        >
                          Try again
                        </button>
                        <button
                          type="button"
                          onClick={handleIterateFocus}
                          className="h-9 px-4 rounded-lg border border-slate-200 dark:border-slate-700 text-[13px] font-semibold text-slate-600 dark:text-slate-300 hover:border-brand-primary-border hover:text-brand-primary-hover transition-colors"
                        >
                          Iterate with AI
                        </button>
                        <button
                          type="button"
                          onClick={handleViewReasoningStream}
                          className="text-xs underline text-slate-500 hover:text-slate-600 dark:hover:text-slate-400 ml-1"
                        >
                          View reasoning stream
                        </button>
                      </div>
                    </div>
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      )}

      {/* TERMINAL DOCK — one docked log pane beneath every active stage;
          controlled expand (default: expanded while generating). */}
      {(jobId || isLoading || generationStatus === 'completed' || generationStatus === 'failed') && (
        <motion.div
          layout
          ref={agentLogRef}
          key="agent-log"
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          className="w-full"
        >
          <UnifiedAgentLog
            logs={validationLogs.map((log) => ({
              timestamp: log.timestamp || new Date().toISOString(),
              stage: log.stage,
              status: log.status,
              message: log.message,
            }))}
            isExpanded={terminalOpen}
            onToggleExpand={(v) => setTerminalOverride(v)}
          />
        </motion.div>
      )}

      {/* U1.2 — provider reachability gate (blocking, but skippable) */}
      <ProviderUnreachableDialog
        isOpen={generationPreflight.isBlocked}
        endpoint={generationPreflight.endpoint}
        detail={generationPreflight.blockedResult?.detail || ''}
        isRetrying={generationPreflight.isChecking}
        onRetry={() => { void generationPreflight.retry(); }}
        onContinueAnyway={generationPreflight.continueAnyway}
        onCancel={generationPreflight.cancel}
      />
    </div>
  );
};

export default GeneratorUI;
