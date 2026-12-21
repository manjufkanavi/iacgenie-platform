// SPDX-License-Identifier: MPL-2.0
/**
 * ⌘K command palette — EVOLUTION-PLAN §5 U1.4.
 *
 * Mounted once by LayoutShell. Opens on Cmd/Ctrl+K (internally registered, so
 * any mount point works) or through `openCommandPalette()` from anywhere else
 * (the TopBar affordance).
 *
 * Graceful degradation is a hard requirement: every entity source is fetched
 * independently and a failure simply removes that group. Pages and actions are
 * static, so the palette ALWAYS works offline.
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { CornerDownLeft, Search } from 'lucide-react';
import Modal from '../ui/Modal';
import { projectService } from '../services/projectService';
import { workflowService } from '../services/workflowService';
import { generationService } from '../services/generationService';
import { useProjectStore } from '../store/useProjectStore';
import {
  buildEntityGroups,
  flattenScoredGroups,
  searchEntities,
  type EntityGroup,
  type EntityItem,
  type GenerationLike,
  type ProjectLike,
  type RunLike,
  type ScoredEntityItem,
} from '../services/entityIndex';
import { STAGE_PIPELINES, type ToolId } from '../constants/stagePipelines';

/** Debounce applied to entity indexing (network fan-out) — spec: 150ms. */
export const INDEX_DEBOUNCE_MS = 150;

export const RECENTS_STORAGE_KEY = 'iacgenie.commandPalette.recents.v1';
export const MAX_RECENTS = 5;

export const OPEN_PALETTE_EVENT = 'iacgenie:open-command-palette';

/** Imperative opener for affordances that live outside the palette mount. */
export function openCommandPalette(): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(OPEN_PALETTE_EVENT));
}

/** Nav shortcuts. Routes verified against App.tsx (URLs never renamed). */
export const COMMAND_ACTIONS: EntityItem[] = [
  { id: 'action:new-generation', title: 'New generation', subtitle: 'Start a run from a prompt', keywords: ['generate', 'prompt'], href: '/generator' },
  { id: 'action:architect', title: 'Open Architect', subtitle: 'Compare priced designs', keywords: ['design'], href: '/architect' },
  { id: 'action:runs', title: 'Go to Runs', subtitle: 'Every pipeline execution', keywords: ['workflows', 'history'], href: '/pipelines' },
  { id: 'action:settings', title: 'Go to Settings', subtitle: 'Project, models, Git', keywords: ['configure'], href: '/settings' },
  { id: 'action:model-config', title: 'Connect an AI model', subtitle: 'Providers and endpoints', keywords: ['llm', 'provider'], href: '/settings/model-config' },
  { id: 'action:docs', title: 'Read the docs', subtitle: 'Guides and glossary', keywords: ['help'], href: '/docs' },
];

/** T7 — event bridge: page-level IDE state listens, palette stays decoupled. */
export const IDE_COMMAND_EVENT = 'iacgenie:ide-command';

/** Fixed IDE command ids (stable contract; T9 routes them). */
const IDE_PANEL_COMMANDS: EntityItem[] = [
  { id: 'panel:explorer', title: 'Show Explorer', subtitle: 'File tree sidebar', keywords: ['ide', 'files', 'tree'] },
  { id: 'panel:search', title: 'Show Search', subtitle: 'Search across generated files', keywords: ['ide', 'find', 'grep'] },
  { id: 'panel:scm', title: 'Show Source Control', subtitle: 'Commit and repositories', keywords: ['ide', 'git', 'commit'] },
  { id: 'panel:problems', title: 'Show Problems', subtitle: 'Diagnostics and errors', keywords: ['ide', 'errors', 'diagnostics'] },
  { id: 'panel:security', title: 'Show Security', subtitle: 'Checkov and Trivy findings', keywords: ['ide', 'checkov', 'trivy'] },
  { id: 'panel:ai', title: 'Show AI Assistant', subtitle: 'Conversation and patch proposals', keywords: ['ide', 'copilot', 'chat'] },
  { id: 'view:toggle-terminal', title: 'Toggle Terminal', subtitle: 'Collapse or expand the bottom dock terminal', keywords: ['ide', 'dock', 'console'] },
  { id: 'git:commit', title: 'Git Commit', subtitle: 'Commit staged changes', keywords: ['ide', 'scm', 'vcs'] },
  { id: 'tofu:approve-apply', title: 'Approve & Apply', subtitle: 'Approve the pending OpenTofu apply', keywords: ['ide', 'approval', 'deploy'] },
  { id: 'scan:security', title: 'Run Security Scan', subtitle: 'trivy config + checkov on demand', keywords: ['ide', 'scan', 'audit'] },
];

/** Run-stage commands derived from the pipeline catalog (ids stay unique per tool). */
const RUN_STAGE_COMMANDS: EntityItem[] = (Object.keys(STAGE_PIPELINES) as ToolId[]).flatMap((tool) =>
  STAGE_PIPELINES[tool].map((stage) => ({
    id: `stage:${tool}:${stage.id}`,
    title: `Run ${stage.label} (${tool})`,
    subtitle: stage.cmd,
    keywords: ['run', 'stage', 'pipeline', tool, stage.id],
  }))
);

/** Default static IDE command catalog — consumers may pass their own via `ideCommands`. */
export const IDE_COMMANDS: EntityItem[] = [...IDE_PANEL_COMMANDS, ...RUN_STAGE_COMMANDS];

// P2-3 — 'settings' sits right after 'pages': deep links into every tab.
/** T7 — 'ide' appended additively; entityIndex.ts stays read-only. */
type PaletteGroupId = EntityGroup['id'] | 'ide';

const GROUP_ORDER: PaletteGroupId[] = ['recents', 'pages', 'settings', 'projects', 'runs', 'generations', 'actions', 'ide'];

const FALLBACK_LABELS: Record<EntityGroup['id'], string> = {
  recents: 'Recently opened',
  pages: 'Pages',
  settings: 'Settings',
  projects: 'Projects',
  runs: 'Runs',
  generations: 'Generations',
  actions: 'Actions',
};

interface StoredRecent {
  id: string;
  title: string;
  subtitle?: string;
  href?: string;
}

const readRecents = (): EntityItem[] => {
  try {
    const raw = window.localStorage.getItem(RECENTS_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter((entry): entry is StoredRecent => !!entry && typeof entry.id === 'string')
      .slice(0, MAX_RECENTS)
      .map((entry) => ({
        id: `recent:${entry.id}`,
        title: entry.title || entry.id,
        subtitle: entry.subtitle,
        keywords: ['recent'],
        href: entry.href,
      }));
  } catch {
    return [];
  }
};

const writeRecents = (entries: StoredRecent[]): void => {
  try {
    window.localStorage.setItem(RECENTS_STORAGE_KEY, JSON.stringify(entries.slice(0, MAX_RECENTS)));
  } catch {
    /* private mode — recents simply do not persist */
  }
};

export interface CommandPaletteProps {
  /** Controlled escape hatch; omit to let the palette own its visibility. */
  isOpen?: boolean;
  onClose?: () => void;
  /**
   * T7 — optional IDE command entries rendered in the 'ide' group. Selecting
   * one dispatches the `iacgenie:ide-command` CustomEvent instead of writing
   * recents/navigating, so page-level IDE state stays decoupled (T9 consumes).
   */
  ideCommands?: EntityItem[];
}

const CommandPalette: React.FC<CommandPaletteProps> = ({ isOpen: controlledOpen, onClose, ideCommands }) => {
  const navigate = useNavigate();
  const [internalOpen, setInternalOpen] = useState(false);
  const isOpen = controlledOpen ?? internalOpen;

  const [query, setQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);
  const [projects, setProjects] = useState<ProjectLike[]>([]);
  const [runs, setRuns] = useState<RunLike[]>([]);
  const [generations, setGenerations] = useState<GenerationLike[]>([]);
  const [recents, setRecents] = useState<EntityItem[]>(() => readRecents());
  const inputRef = useRef<HTMLInputElement>(null);

  const projectId = useProjectStore((state) => state.currentProjectId);

  const close = useCallback(() => {
    setInternalOpen(false);
    setQuery('');
    setActiveIndex(0);
    onClose?.();
  }, [onClose]);

  const open = useCallback(() => {
    setInternalOpen(true);
    setActiveIndex(0);
  }, []);

  // Global ⌘K / Ctrl+K, plus the imperative event bridge.
  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        if (isOpen) close();
        else open();
      }
    };
    const handleOpenEvent = () => open();

    window.addEventListener('keydown', handleKeyDown);
    window.addEventListener(OPEN_PALETTE_EVENT, handleOpenEvent);
    return () => {
      window.removeEventListener('keydown', handleKeyDown);
      window.removeEventListener(OPEN_PALETTE_EVENT, handleOpenEvent);
    };
  }, [isOpen, open, close]);

  // Focus + reset whenever the palette becomes visible.
  useEffect(() => {
    if (!isOpen) return;
    setQuery('');
    setActiveIndex(0);
    setRecents(readRecents());
    const raf = window.setTimeout(() => inputRef.current?.focus(), 0);
    return () => window.clearTimeout(raf);
  }, [isOpen]);

  // Debounced entity indexing. Each source fails independently: a dead service
  // drops its own group and nothing else.
  useEffect(() => {
    if (!isOpen) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      void (async () => {
        const [projectRows, runRows, generationRows] = await Promise.all([
          projectService
            .listProjects()
            .then((rows) => (Array.isArray(rows) ? rows : []))
            .catch(() => [] as ProjectLike[]),
          workflowService
            .getPipelines({ limit: 20 })
            .then((response: any) => {
              const sessions = response?.data?.sessions;
              return Array.isArray(sessions) ? sessions : [];
            })
            .catch(() => [] as RunLike[]),
          projectId
            ? generationService
                .listGenerations(projectId, undefined, 1, 10)
                .then((payload) => (Array.isArray(payload?.generations) ? payload.generations : []))
                .catch(() => [] as GenerationLike[])
            : Promise.resolve([] as GenerationLike[]),
        ]);
        if (cancelled) return;
        setProjects(projectRows as ProjectLike[]);
        setRuns(runRows as RunLike[]);
        setGenerations(generationRows as GenerationLike[]);
      })();
    }, INDEX_DEBOUNCE_MS);

    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [isOpen, projectId]);

  const groups = useMemo<EntityGroup[]>(() => {
    const indexed = buildEntityGroups({ projects, runs, generations });
    const assembled: (EntityGroup | { id: 'ide'; label: string; items: EntityItem[] })[] = [
      ...indexed,
      { id: 'actions', label: FALLBACK_LABELS.actions, items: COMMAND_ACTIONS },
    ];
    if (recents.length > 0) {
      assembled.unshift({ id: 'recents', label: FALLBACK_LABELS.recents, items: recents });
    }
    // T7 — the 'ide' group only exists when the caller supplies commands.
    if (ideCommands && ideCommands.length > 0) {
      assembled.push({ id: 'ide', label: 'IDE commands', items: ideCommands });
    }
    return GROUP_ORDER.map((id) => assembled.find((group) => group.id === id)).filter(
      (group): group is EntityGroup => Boolean(group)
    );
  }, [projects, runs, generations, recents, ideCommands]);

  // 'ide' is a palette-local group id (entityIndex.ts stays read-only).
  const visibleGroups = useMemo(
    () => searchEntities(groups as EntityGroup[], query),
    [groups, query]
  );
  const flatItems = useMemo(() => flattenScoredGroups(visibleGroups), [visibleGroups]);

  // T7 — membership set decides between the event bridge and legacy activation.
  const ideCommandIds = useMemo(
    () => new Set((ideCommands || []).map((item) => item.id)),
    [ideCommands]
  );

  const activate = useCallback(
    (item: ScoredEntityItem) => {
      // T7 — IDE commands leave the app via the event bridge; no recents write,
      // no navigation (they have no route — T9 owns routing).
      if (ideCommandIds.has(item.id)) {
        window.dispatchEvent(new CustomEvent(IDE_COMMAND_EVENT, { detail: { commandId: item.id } }));
        close();
        return;
      }
      const stored: StoredRecent = {
        id: item.id.replace(/^recent:/, ''),
        title: item.title,
        subtitle: item.subtitle,
        href: item.href,
      };
      const next = readRecentsRaw(stored).slice(0, MAX_RECENTS);
      writeRecents(next);
      setRecents(readRecents());
      close();
      if (item.href) navigate(item.href);
    },
    [close, navigate, ideCommandIds]
  );

  const handleKeyDown = (event: React.KeyboardEvent) => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setActiveIndex((prev) => (flatItems.length === 0 ? 0 : (prev + 1) % flatItems.length));
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setActiveIndex((prev) => (flatItems.length === 0 ? 0 : (prev - 1 + flatItems.length) % flatItems.length));
    } else if (event.key === 'Enter') {
      event.preventDefault();
      const item = flatItems[activeIndex];
      if (item) activate(item);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      close();
    }
  };

  if (!isOpen) return null;

  let runningIndex = -1;

  return (
    <Modal isOpen={isOpen} onClose={close} size="xl" showCloseButton={false}>
      <div data-testid="command-palette" className="-mx-6 -mb-6">
        <div className="flex items-center gap-3 px-5 py-4 border-b border-slate-100 dark:border-slate-700">
          <Search className="h-4 w-4 text-slate-400" />
          <input
            ref={inputRef}
            data-testid="command-palette-input"
            type="text"
            role="combobox"
            aria-expanded="true"
            aria-controls="command-palette-results"
            aria-label="Search pages, projects, runs and actions"
            placeholder="Search pages, projects, runs…"
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setActiveIndex(0);
            }}
            onKeyDown={handleKeyDown}
            className="w-full bg-transparent text-sm text-slate-800 dark:text-slate-100 placeholder:text-slate-500 outline-none"
          />
          <kbd className="px-1.5 py-0.5 rounded border border-slate-200 dark:border-slate-600 text-xs font-bold uppercase text-slate-600 dark:text-slate-400">
            esc
          </kbd>
        </div>

        <div id="command-palette-results" role="listbox" className="max-h-[60vh] overflow-y-auto p-2">
          {visibleGroups.map((group) => (
            <section key={group.id} data-testid={`palette-group-${group.id}`} className="mb-2">
              <h4 className="px-3 py-1 text-xs font-bold uppercase tracking-wider text-slate-600 dark:text-slate-400">
                {FALLBACK_LABELS[group.id] || group.label}
              </h4>
              <ul>
                {group.items.map((item) => {
                  runningIndex += 1;
                  const index = runningIndex;
                  const selected = index === activeIndex;
                  return (
                    <li key={item.id}>
                      <button
                        type="button"
                        role="option"
                        aria-selected={selected}
                        data-testid={`palette-item-${item.id}`}
                        data-active={selected ? 'true' : 'false'}
                        onMouseEnter={() => setActiveIndex(index)}
                        onClick={() => activate(item)}
                        className={`w-full flex items-center justify-between gap-3 px-3 py-2 rounded-lg text-left text-sm transition-colors ${
                          selected
                            ? 'bg-brand-primary/10 text-brand-primary'
                            : 'text-slate-700 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-700/50'
                        }`}
                      >
                        <span className="min-w-0">
                          <span className="block truncate font-medium">{item.title}</span>
                          {item.subtitle && (
                            <span className="block truncate text-xs text-slate-500 dark:text-slate-400">{item.subtitle}</span>
                          )}
                        </span>
                        {selected && <CornerDownLeft className="h-3.5 w-3.5 flex-shrink-0" />}
                      </button>
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}

          {flatItems.length === 0 && (
            <p data-testid="command-palette-empty" className="px-4 py-10 text-center text-sm text-slate-500 dark:text-slate-400">
              No matches for “{query}”.
            </p>
          )}
        </div>
      </div>
    </Modal>
  );
};

/** Dedupes a freshly activated entry ahead of the persisted list. */
function readRecentsRaw(fresh: StoredRecent): StoredRecent[] {
  try {
    const raw = window.localStorage.getItem(RECENTS_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    const prior: StoredRecent[] = Array.isArray(parsed) ? parsed : [];
    return [fresh, ...prior.filter((entry) => entry && entry.id !== fresh.id)];
  } catch {
    return [fresh];
  }
}

export default CommandPalette;
