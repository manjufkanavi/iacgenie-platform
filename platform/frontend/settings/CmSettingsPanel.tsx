// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  ServerCog,
  Boxes,
  Cloud,
  FlaskConical,
  GitBranch,
  KeyRound,
  Link2,
  PlugZap,
  Radar,
  RefreshCw,
  Save,
  Check,
  X,
} from 'lucide-react';
import Card from '../ui/Card';
import Button from '../ui/Button';
import toast from 'react-hot-toast';
import { useAppStore } from '../store/useAppStore';
import { projectService } from '../services/projectService';
import {
  cmService,
  type CmBinding,
  type CmGiteaStatus,
  type CmRepoCheckResult,
  type CmRun,
  type CmTool,
  type InventoryMode,
} from '../services/cmService';
import { errorMessage } from './utils/errorMessage';
import type { CmDriftChannel, CmSimProfile, ProjectCmSettings } from '../types';

/**
 * Settings ▸ Configuration Management — EVOLUTION-PLAN F1.5.
 *
 * Three jobs, in the order a human meets them:
 *
 * 1. PICK THE TOOL. Four plainly-worded cards (None / Ansible / Chef / Puppet)
 *    plus a comparison strip. Persistence rides the EXISTING project verb
 *    (`projectService.updateProject(id, { cm_tool })`, backend support since
 *    migration 019) - no parallel endpoint is invented for it.
 * 2. BIND THE REPOSITORY. One binding per project, named `pipeline`, carrying
 *    the repo coordinates, the inventory mode and the secrets PATH. "Test
 *    connection" probes the SAME candidate ladder the runner uses, so a green
 *    tick here predicts the converge instead of promising it.
 * 3. SHOW THE HISTORY. Recent runs, newest first, with an honest empty state.
 *
 * HONESTY RULES CARRIED OVER FROM THE BACKEND: secret_ref is displayed and
 * edited as a Vault/OpenBao KEY PATH and never as a value; a failed probe is
 * rendered as a failed probe; a read-only visitor sees the configuration but
 * not the controls.
 */

interface CmSettingsPanelProps {
  projectId: string;
}

/** Name of the binding the pipeline runs against (mirrors cm_stages.PIPELINE_BINDING_NAME). */
const PIPELINE_BINDING_NAME = 'pipeline';

interface ToolOption {
  id: CmTool;
  label: string;
  gloss: string;
  syntax: string;
  agent: string;
  bestFor: string;
}

const TOOL_OPTIONS: ToolOption[] = [
  {
    id: 'none',
    label: 'None',
    gloss: 'No project default — a request that declares configuration management will ask you to elect a tool.',
    syntax: '—',
    agent: '—',
    bestFor: 'Infrastructure that needs no post-apply software setup.',
  },
  {
    id: 'ansible',
    label: 'Ansible',
    gloss: 'Simplest: YAML playbooks pushed over SSH.',
    syntax: 'YAML playbooks',
    agent: 'No agent (SSH)',
    bestFor: 'Small fleets and one-off configuration pushes.',
  },
  {
    id: 'chef',
    label: 'Chef',
    gloss: 'Ruby DSL, agent-based.',
    syntax: 'Ruby DSL cookbooks',
    agent: 'yes (chef-client)',
    bestFor: 'Complex, versioned server roles at scale.',
  },
  {
    id: 'puppet',
    label: 'Puppet',
    gloss: 'Declarative catalog, agent-based.',
    syntax: 'Puppet manifests / Bolt YAML',
    agent: 'yes (puppet agent)',
    bestFor: 'Large estates wanting declarative desired state.',
  },
];

const toolLabel = (id: CmTool): string => TOOL_OPTIONS.find((option) => option.id === id)?.label ?? id;

/** T4 (migration 060): cloud-provider election cards, mirroring TOOL_OPTIONS.
 *  ALL provider x CM-tool pairs are supported — no cross-field restrictions. */
type CloudProviderId = 'aws' | 'gcp' | 'azure';

interface CloudOption {
  id: CloudProviderId;
  label: string;
  gloss: string;
}

const CLOUD_OPTIONS: CloudOption[] = [
  {
    id: 'aws',
    label: 'AWS',
    gloss: 'Amazon Web Services — the default target every project started on.',
  },
  {
    id: 'gcp',
    label: 'GCP',
    gloss: 'Google Cloud Platform — generated modules target Google providers.',
  },
  {
    id: 'azure',
    label: 'Azure',
    gloss: 'Microsoft Azure — generated modules target Azure providers.',
  },
];

const INVENTORY_MODE_LABELS: Record<InventoryMode, { label: string; hint: string }> = {
  tofu_outputs: {
    label: 'Derived from Terraform outputs',
    hint: 'Hosts are read from the OpenTofu state after Apply — the default.',
  },
  manual: {
    label: 'Manual host list',
    hint: 'You type the hosts; they are stored verbatim on the binding.',
  },
};

const RUN_STATUS_DOT: Record<string, string> = {
  succeeded: 'bg-emerald-500',
  failed: 'bg-red-500',
  running: 'bg-blue-500 animate-pulse',
  queued: 'bg-slate-400',
};

/** Sandbox fidelity profiles offered when `cm_sim_enabled` is on (t_d43eed61). */
const SIM_PROFILE_OPTIONS: { id: CmSimProfile; label: string; hint: string }[] = [
  {
    id: 'container-native',
    label: 'Containers as nodes',
    hint: 'Full converge + verify against simulated containers.',
  },
  {
    id: 'tfstate-mirror',
    label: 'Tfstate mirror',
    hint: 'Read real state; check/noop only — never mutates anything.',
  },
  {
    id: 'plan-only',
    label: 'Plan only',
    hint: 'Lint + syntax checks; no convergence at all.',
  },
];

/** Drift scan cadences stored as `cm_drift_interval_minutes` integers. */
const DRIFT_INTERVAL_OPTIONS: { minutes: number; label: string }[] = [
  { minutes: 30, label: 'Every 30 minutes' },
  { minutes: 60, label: 'Every hour' },
  { minutes: 360, label: 'Every 6 hours' },
  { minutes: 720, label: 'Every 12 hours' },
  { minutes: 1440, label: 'Daily' },
  { minutes: 10080, label: 'Weekly' },
];

/** Notification channels for drift findings (`cm_drift_channels`). */
const DRIFT_CHANNEL_OPTIONS: { id: CmDriftChannel; label: string }[] = [
  { id: 'in-app', label: 'In-app' },
  { id: 'email', label: 'Email' },
  { id: 'webhook', label: 'Webhook' },
  { id: 'slack', label: 'Slack' },
  { id: 'teams', label: 'Teams' },
];

/** Comma/newline separated host text ⇄ the `inventory.hosts` shape the API stores. */
const parseHosts = (raw: string): string[] =>
  raw
    .split(/[,\n\r]+/)
    .map((entry) => entry.trim())
    .filter(Boolean);

const hostsToText = (inventory: Record<string, unknown> | undefined): string => {
  const hosts = (inventory as { hosts?: unknown } | undefined)?.hosts;
  if (!Array.isArray(hosts)) return '';
  return hosts
    .map((host) => (typeof host === 'string' ? host : String((host as { hostname?: unknown })?.hostname ?? '')))
    .filter(Boolean)
    .join('\n');
};

const formatDate = (value?: string): string => {
  if (!value) return 'never';
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString();
};

const CmSettingsPanel: React.FC<CmSettingsPanelProps> = ({ projectId }) => {
  const currentProject = useAppStore((state) => state.currentProject);
  const setProject = useAppStore((state) => state.setProject);
  const hasProjectEditAccess = useAppStore((state) => state.hasProjectEditAccess);
  const canEdit = Boolean(projectId) && hasProjectEditAccess(projectId);

  const storedTool = ((currentProject as { cm_tool?: string } | null)?.cm_tool || 'none') as CmTool;
  const [tool, setTool] = useState<CmTool>(storedTool);
  // T4: cloud provider rides the SAME project verb as cm_tool (migration 060).
  const storedCloud = ((currentProject as { cloud_provider?: string } | null)?.cloud_provider || 'aws') as CloudProviderId;
  const [cloud, setCloud] = useState<CloudProviderId>(storedCloud);
  const cloudDirty = cloud !== storedCloud;
  /** Card clicked while an unsaved selection exists: awaiting confirm-or-cancel. */
  const [pendingTool, setPendingTool] = useState<CmTool | null>(null);
  const toolDirty = tool !== storedTool;
  const [savingTool, setSavingTool] = useState(false);

  // Sandbox + drift settings ride the same project row (t_d43eed61). Defaults
  // here mirror the backend backfill so a pre-feature project renders sanely.
  const storedCm = (currentProject ?? {}) as ProjectCmSettings & { cm_tool?: string };
  const storedSimEnabled = storedCm.cm_sim_enabled ?? false;
  const storedSimProfile = storedCm.cm_sim_profile ?? 'container-native';
  const storedDriftEnabled = storedCm.cm_drift_enabled ?? false;
  const storedDriftInterval = storedCm.cm_drift_interval_minutes ?? 1440;
  const storedDriftChannels = storedCm.cm_drift_channels ?? ['in-app'];
  const [simEnabled, setSimEnabled] = useState<boolean>(storedSimEnabled);
  const [simProfile, setSimProfile] = useState<CmSimProfile>(storedSimProfile);
  const [driftEnabled, setDriftEnabled] = useState<boolean>(storedDriftEnabled);
  const [driftInterval, setDriftInterval] = useState<number>(storedDriftInterval);
  const [driftChannels, setDriftChannels] = useState<CmDriftChannel[]>(storedDriftChannels);
  const cmSettingsDirty =
    simEnabled !== storedSimEnabled ||
    simProfile !== storedSimProfile ||
    driftEnabled !== storedDriftEnabled ||
    driftInterval !== storedDriftInterval ||
    driftChannels.join(',') !== storedDriftChannels.join(',');

  const [binding, setBinding] = useState<CmBinding | null>(null);
  const [repoUrl, setRepoUrl] = useState('');
  const [repoBranch, setRepoBranch] = useState('');
  const [repoSubdir, setRepoSubdir] = useState('');
  const [inventoryMode, setInventoryMode] = useState<InventoryMode>('tofu_outputs');
  const [hostsText, setHostsText] = useState('');
  const [secretRef, setSecretRef] = useState('');
  const [savingBinding, setSavingBinding] = useState(false);

  const [gitea, setGitea] = useState<CmGiteaStatus | null>(null);
  const [probe, setProbe] = useState<CmRepoCheckResult | null>(null);
  const [probing, setProbing] = useState(false);

  const [runs, setRuns] = useState<CmRun[]>([]);
  const [loadingRuns, setLoadingRuns] = useState(false);

  /** Adopt a binding row into the form (called on load and after every save). */
  const applyBinding = useCallback((row: CmBinding | null) => {
    setBinding(row);
    setRepoUrl(row?.repo_url ?? '');
    setRepoBranch(row?.repo_branch ?? '');
    setRepoSubdir(row?.repo_subdir ?? '');
    setInventoryMode((row?.inventory_mode ?? 'tofu_outputs') as InventoryMode);
    setSecretRef(row?.secret_ref ?? '');
    setHostsText(hostsToText(row?.inventory));
  }, []);

  const loadBindings = useCallback(async () => {
    if (!projectId) return;
    try {
      const bindings = await cmService.listBindings(projectId);
      applyBinding(bindings.find((item) => item.name === PIPELINE_BINDING_NAME) ?? bindings[0] ?? null);
    } catch (error) {
      // A missing/again-unauthorized read is not a catastrophe: the tool picker
      // still works, and the binding section explains itself.
      toast.error(errorMessage(error, 'Could not load configuration-management bindings.'));
    }
  }, [applyBinding, projectId]);

  const loadRuns = useCallback(async () => {
    if (!projectId) return;
    setLoadingRuns(true);
    try {
      setRuns(await cmService.listRuns(projectId, 5));
    } catch (error) {
      toast.error(errorMessage(error, 'Could not load configuration-management runs.'));
    } finally {
      setLoadingRuns(false);
    }
  }, [projectId]);

  useEffect(() => {
    setTool(storedTool);
    setPendingTool(null);
  }, [storedTool]);

  // Re-sync the cloud selection whenever the persisted row changes.
  useEffect(() => {
    setCloud(storedCloud);
  }, [storedCloud]);

  // Re-sync sandbox/drift state whenever the persisted project row changes
  // (initial load, or after a save wrote fresh values into the store).
  const storedChannelsKey = storedDriftChannels.join(',');
  useEffect(() => {
    setSimEnabled(storedSimEnabled);
    setSimProfile(storedSimProfile);
    setDriftEnabled(storedDriftEnabled);
    setDriftInterval(storedDriftInterval);
    setDriftChannels(storedChannelsKey ? (storedChannelsKey.split(',') as CmDriftChannel[]) : []);
  }, [storedSimEnabled, storedSimProfile, storedDriftEnabled, storedDriftInterval, storedChannelsKey]);

  useEffect(() => {
    void loadBindings();
    void loadRuns();
    cmService
      .giteaStatus()
      .then(setGitea)
      .catch(() => setGitea(null));
  }, [loadBindings, loadRuns]);

  const handleSaveTool = async () => {
    if (!projectId) {
      toast.error('Select a project first.');
      return;
    }
    setSavingTool(true);
    try {
      // cm_tool + the sandbox/drift settings ride the SAME project verb; the
      // backend validates and echoes all of them back (PUT /api/projects).
      const patch = {
        cm_tool: tool,
        cloud_provider: cloud,
        cm_sim_enabled: simEnabled,
        cm_sim_profile: simProfile,
        cm_drift_enabled: driftEnabled,
        cm_drift_interval_minutes: driftInterval,
        cm_drift_channels: driftChannels,
      };
      const saved = await projectService.updateProject(projectId, patch as never);
      // Keep the store truthful: storedTool is the persisted baseline the unsaved
      // banner compares against, and a remount re-reads it.
      setProject({ ...(currentProject ?? {}), ...saved, ...patch } as never);
      toast.success(tool === 'none' ? 'Configuration management disabled.' : `Saved: ${tool}.`);
    } catch (error) {
      // House honesty doctrine: surface the server's message (a structured 422
      // names the offending vocabulary word) and revert the card selections so
      // the panel never shows an election that was not persisted.
      toast.error(errorMessage(error, 'Could not save the configuration tool.'));
      setTool(storedTool);
      setCloud(storedCloud);
    } finally {
      setSavingTool(false);
    }
  };

  /** Cancel semantics for the sandbox/drift edits: snap back to stored values. */
  const handleDiscardCmSettings = () => {
    setSimEnabled(storedSimEnabled);
    setSimProfile(storedSimProfile);
    setDriftEnabled(storedDriftEnabled);
    setDriftInterval(storedDriftInterval);
    setDriftChannels(storedDriftChannels);
  };

  const handleTestConnection = async () => {
    if (!projectId) return;
    if (!repoUrl.trim()) {
      toast.error('Enter a repository URL first.');
      return;
    }
    setProbing(true);
    setProbe(null);
    try {
      setProbe(
        await cmService.repoCheck(projectId, {
          repo_url: repoUrl.trim(),
          repo_branch: repoBranch.trim() || null,
          repo_subdir: repoSubdir.trim() || null,
        }),
      );
    } catch (error) {
      toast.error(errorMessage(error, 'Repository check failed.'));
    } finally {
      setProbing(false);
    }
  };

  const handleSaveBinding = async () => {
    if (!projectId) {
      toast.error('Select a project first.');
      return;
    }
    if (tool === 'none') {
      // The binding contract cannot express 'none': BindingCreate requires
      // Literal["ansible", "chef", "puppet"] (routers/cm.py) and migration 017
      // CHECKs cm_bindings.cm_type. The former coercion to 'ansible' configured
      // a tool nobody chose.
      toast.error('Choose a configuration manager before binding a repository.');
      return;
    }
    const patch = {
      name: PIPELINE_BINDING_NAME,
      cm_type: tool,
      repo_url: repoUrl.trim() || null,
      repo_branch: repoBranch.trim() || null,
      repo_subdir: repoSubdir.trim() || null,
      inventory_mode: inventoryMode,
      secret_ref: secretRef.trim() || null,
      inventory: { hosts: parseHosts(hostsText) },
      enabled: true,
    };
    setSavingBinding(true);
    try {
      const saved = binding
        ? await cmService.updateBinding(projectId, binding.id, patch)
        : await cmService.createBinding(projectId, patch);
      applyBinding(saved);
      toast.success('Binding saved.');
    } catch (error) {
      toast.error(errorMessage(error, 'Could not save the binding.'));
    } finally {
      setSavingBinding(false);
    }
  };

  const comparisonStrip = useMemo(
    () => (
      <dl className="mt-3 grid grid-cols-1 sm:grid-cols-3 gap-2 text-xs">
        {[
          { term: 'Syntax', value: TOOL_OPTIONS.find((option) => option.id === tool)?.syntax ?? '—' },
          { term: 'Agent required', value: TOOL_OPTIONS.find((option) => option.id === tool)?.agent ?? '—' },
          { term: 'Best for', value: TOOL_OPTIONS.find((option) => option.id === tool)?.bestFor ?? '—' },
        ].map((cell) => (
          <div key={cell.term} className="rounded-lg bg-slate-50/70 dark:bg-slate-800/60 px-2 py-1.5">
            <dt className="uppercase tracking-wide text-slate-600 dark:text-slate-400">{cell.term}</dt>
            <dd className="text-slate-700 dark:text-slate-200">{cell.value}</dd>
          </div>
        ))}
      </dl>
    ),
    [tool],
  );

  return (
    <div className="space-y-6" data-testid="settings-cm-panel">
      {!canEdit && (
        <div
          className="rounded-xl border border-amber-200 bg-amber-50/70 px-4 py-3 text-sm text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
          data-testid="settings-cm-readonly"
        >
          You have read-only access to this project — only owners and admins can change configuration management.
        </div>
      )}

      {/* 0. Cloud provider (T4, migration 060) ------------------------------ */}
      <Card className="border-slate-200 dark:border-slate-700" data-testid="settings-cm-cloud">
        <div className="flex items-center gap-2">
          <Cloud className="w-5 h-5 text-brand-primary" />
          <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Cloud provider</h2>
        </div>
        <p
          className="mt-1 text-sm text-slate-500 dark:text-slate-400"
          data-testid="settings-cm-cloud-copy"
        >
          Which cloud this project targets. Saved with the configuration tool below — every provider works
          with every tool; the infrastructure stage stays OpenTofu regardless.
        </p>

        <div className="mt-4 grid grid-cols-1 sm:grid-cols-3 gap-3">
          {CLOUD_OPTIONS.map((option) => {
            const selected = cloud === option.id;
            return (
              <button
                key={option.id}
                type="button"
                disabled={!canEdit}
                aria-pressed={selected}
                data-testid={`settings-cm-cloud-${option.id}`}
                onClick={() => setCloud(option.id)}
                className={`min-h-[44px] text-left rounded-xl border px-4 py-3 transition-all disabled:cursor-not-allowed disabled:opacity-60 ${
                  selected
                    ? 'border-brand-primary ring-2 ring-brand-primary/30 bg-brand-primary/5'
                    : 'border-slate-200 dark:border-slate-700 hover:border-brand-primary/40'
                }`}
              >
                <div className="flex items-center justify-between">
                  <span className="font-semibold text-slate-900 dark:text-slate-50">{option.label}</span>
                  {selected && <Check className="w-4 h-4 text-brand-primary" />}
                </div>
                <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">{option.gloss}</p>
              </button>
            );
          })}
        </div>

        {canEdit && cloudDirty && (
          <div
            className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/70 px-4 py-3 text-sm text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
            data-testid="settings-cm-cloud-dirty"
          >
            <span>
              Unsaved change — {CLOUD_OPTIONS.find((option) => option.id === cloud)?.label} selected but not
              saved. Press &quot;Save tool&quot; to persist it.
            </span>
            <Button variant="ghost" size="sm" data-testid="settings-cm-cloud-discard" onClick={() => setCloud(storedCloud)}>
              Discard
            </Button>
          </div>
        )}
      </Card>

      {/* 1. Tool picker ---------------------------------------------------- */}
      <Card className="border-slate-200 dark:border-slate-700" data-testid="settings-cm-tools">
        <div className="flex items-center gap-2">
          <Boxes className="w-5 h-5 text-brand-primary" />
          <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Configuration tool</h2>
          <span
            data-testid="settings-cm-default-pill"
            className="inline-flex items-center rounded-full bg-slate-100 dark:bg-slate-800 px-2.5 py-1 text-xs font-semibold text-slate-600 dark:text-slate-300"
          >
            Default (fallback)
          </span>
        </div>
        <p
          className="mt-1 text-sm text-slate-500 dark:text-slate-400"
          data-testid="settings-cm-default-copy"
        >
          <span className="font-semibold">Project default</span> configuration tool — the fallback
          used when a request does not declare its own configuration-management components. Requests
          that declare a tool (composite specs) run with their declared tool. Deploys grow a
          Configuration and a Verification stage.
        </p>

        <div className="mt-4 grid grid-cols-1 sm:grid-cols-2 gap-3">
          {TOOL_OPTIONS.map((option) => {
            const selected = tool === option.id;
            return (
              <button
                key={option.id}
                type="button"
                disabled={!canEdit}
                aria-pressed={selected}
                data-testid={`settings-cm-tool-${option.id}`}
                onClick={() => {
                  if (toolDirty && option.id !== tool) {
                    setPendingTool(option.id);
                  } else {
                    setTool(option.id);
                  }
                }}
                className={`min-h-[44px] text-left rounded-xl border px-4 py-3 transition-all disabled:cursor-not-allowed disabled:opacity-60 ${
                  selected
                    ? 'border-brand-primary ring-2 ring-brand-primary/30 bg-brand-primary/5'
                    : 'border-slate-200 dark:border-slate-700 hover:border-brand-primary/40'
                }`}
              >
                <div className="flex items-center justify-between">
                  <span className="font-semibold text-slate-900 dark:text-slate-50">{option.label}</span>
                  {selected && <Check className="w-4 h-4 text-brand-primary" />}
                </div>
                <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">{option.gloss}</p>
              </button>
            );
          })}
        </div>

        {comparisonStrip}

        {canEdit && toolDirty && (
          pendingTool && pendingTool !== tool ? (
            <div
              className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/70 px-4 py-3 text-sm text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
              data-testid="settings-cm-tool-switch"
            >
              <span>
                Discard your unsaved "{toolLabel(tool)}" selection and switch to "{toolLabel(pendingTool)}"?
              </span>
              <span className="flex gap-2">
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="settings-cm-tool-switch-cancel"
                  onClick={() => setPendingTool(null)}
                >
                  Keep {toolLabel(tool)}
                </Button>
                <Button
                  variant="primary"
                  size="sm"
                  data-testid="settings-cm-tool-switch-confirm"
                  onClick={() => {
                    setTool(pendingTool);
                    setPendingTool(null);
                  }}
                >
                  Switch to {toolLabel(pendingTool)}
                </Button>
              </span>
            </div>
          ) : (
            <div
              className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/70 px-4 py-3 text-sm text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
              data-testid="settings-cm-tool-dirty"
            >
              <span>
                Unsaved change — {toolLabel(tool)} selected but not saved. Press "Save tool" to persist it.
              </span>
              <Button
                variant="ghost"
                size="sm"
                data-testid="settings-cm-tool-discard"
                onClick={() => setTool(storedTool)}
              >
                Discard
              </Button>
            </div>
          )
        )}

        <div className="mt-4 flex justify-end border-t border-slate-100 dark:border-slate-700 pt-4">
          <Button
            variant="primary"
            size="sm"
            isLoading={savingTool}
            disabled={!canEdit}
            data-testid="settings-cm-save-tool"
            onClick={handleSaveTool}
          >
            <Save className="w-4 h-4 mr-2" />
            Save tool
          </Button>
        </div>
      </Card>

      {/* 1b. Deployment mode + drift detection (only with a tool chosen) --- */}
      {tool !== 'none' && (
        <Card className="border-slate-200 dark:border-slate-700" data-testid="settings-cm-sandbox-drift">
          <div className="flex items-center gap-2">
            <FlaskConical className="w-5 h-5 text-brand-primary" />
            <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Deployment mode</h2>
          </div>
          <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
            Where Configure/Verify actually run. Real infrastructure touches your live hosts; the simulated
            sandbox never does.
          </p>

          <div className="mt-4 space-y-3">
            <label className="flex items-start gap-3 rounded-xl border border-slate-200 dark:border-slate-600 px-4 py-3">
              <input
                type="checkbox"
                checked={simEnabled}
                disabled={!canEdit}
                data-testid="settings-cm-sandbox-toggle"
                onChange={(event) => setSimEnabled(event.target.checked)}
                className="mt-0.5 h-4 w-4 rounded border-slate-300 text-brand-primary focus:ring-brand-primary"
              />
              <span>
                <span className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-semibold text-slate-900 dark:text-slate-50">
                    Simulated sandbox
                  </span>
                  {simEnabled && (
                    <span
                      className="inline-flex items-center rounded-full bg-violet-50 px-2 py-0.5 text-xs font-semibold uppercase tracking-wide text-violet-700 dark:bg-violet-500/10 dark:text-violet-300"
                      data-testid="settings-cm-sim-badge"
                    >
                      Simulated
                    </span>
                  )}
                </span>
                <span className="mt-0.5 block text-xs text-slate-500 dark:text-slate-400">
                  Off (default): runs against real infrastructure. On: runs in the sandbox below.
                </span>
              </span>
            </label>

            {simEnabled && (
              <label className="block" data-testid="settings-cm-sim-profile-wrap">
                <span className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">
                  Sandbox profile
                </span>
                <select
                  value={simProfile}
                  disabled={!canEdit}
                  data-testid="settings-cm-sandbox-profile"
                  onChange={(event) => setSimProfile(event.target.value as CmSimProfile)}
                  className="mt-1 w-full min-h-[44px] rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-900 px-3 py-2 text-sm"
                >
                  {SIM_PROFILE_OPTIONS.map((option) => (
                    <option key={option.id} value={option.id}>
                      {option.id} — {option.label}
                    </option>
                  ))}
                </select>
                <span className="mt-1 block text-xs text-slate-500 dark:text-slate-400" data-testid="settings-cm-sim-profile-hint">
                  {SIM_PROFILE_OPTIONS.find((option) => option.id === simProfile)?.hint}
                </span>
              </label>
            )}
          </div>

          <div className="mt-5 flex items-center gap-2 border-t border-slate-100 dark:border-slate-700 pt-4">
            <Radar className="w-5 h-5 text-brand-primary" />
            <h3 className="text-base font-semibold text-slate-900 dark:text-slate-50">Drift detection</h3>
          </div>
          <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
            Periodically compare live servers against the declared state and report what wandered.
          </p>

          <div className="mt-3 space-y-3">
            <label className="flex items-start gap-3 rounded-xl border border-slate-200 dark:border-slate-600 px-4 py-3">
              <input
                type="checkbox"
                checked={driftEnabled}
                disabled={!canEdit}
                data-testid="settings-cm-drift-toggle"
                onChange={(event) => setDriftEnabled(event.target.checked)}
                className="mt-0.5 h-4 w-4 rounded border-slate-300 text-brand-primary focus:ring-brand-primary"
              />
              <span>
                <span className="text-sm font-semibold text-slate-900 dark:text-slate-50">
                  Enable scheduled drift scans
                </span>
                <span className="mt-0.5 block text-xs text-slate-500 dark:text-slate-400">
                  Scans run on the cadence below; findings go to the selected channels.
                </span>
              </span>
            </label>

            {driftEnabled && (
              <>
                <label className="block" data-testid="settings-cm-drift-interval-wrap">
                  <span className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">
                    Scan interval
                  </span>
                  <select
                    value={String(driftInterval)}
                    disabled={!canEdit}
                    data-testid="settings-cm-drift-interval"
                    onChange={(event) => setDriftInterval(Number(event.target.value))}
                    className="mt-1 w-full min-h-[44px] rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-900 px-3 py-2 text-sm"
                  >
                    {DRIFT_INTERVAL_OPTIONS.map((option) => (
                      <option key={option.minutes} value={option.minutes}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                </label>

                <fieldset>
                  <legend className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">
                    Notify on
                  </legend>
                  <div className="mt-1 flex flex-wrap gap-2">
                    {DRIFT_CHANNEL_OPTIONS.map((channel) => (
                      <label
                        key={channel.id}
                        className={`inline-flex min-h-[44px] items-center gap-2 rounded-xl border px-3 py-1.5 text-xs font-semibold transition ${
                          driftChannels.includes(channel.id)
                            ? 'border-brand-primary bg-brand-primary/5 text-slate-900 dark:text-slate-50'
                            : 'border-slate-200 dark:border-slate-600 text-slate-600 dark:text-slate-300'
                        }`}
                      >
                        <input
                          type="checkbox"
                          checked={driftChannels.includes(channel.id)}
                          disabled={!canEdit}
                          data-testid={`settings-cm-drift-channel-${channel.id}`}
                          onChange={(event) =>
                            setDriftChannels((current) =>
                              event.target.checked
                                ? [...current, channel.id]
                                : current.filter((entry) => entry !== channel.id),
                            )
                          }
                          className="h-4 w-4 rounded border-slate-300 text-brand-primary focus:ring-brand-primary"
                        />
                        {channel.label}
                      </label>
                    ))}
                  </div>
                </fieldset>
              </>
            )}
          </div>

          {canEdit && (toolDirty || cmSettingsDirty) && (
            <div
              className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/70 px-4 py-3 text-sm text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
              data-testid="settings-cm-settings-dirty"
            >
              <span>Unsaved configuration-management changes.</span>
              <Button
                variant="ghost"
                size="sm"
                data-testid="settings-cm-settings-discard"
                onClick={handleDiscardCmSettings}
              >
                Discard CM changes
              </Button>
            </div>
          )}

          <div className="mt-4 flex justify-end border-t border-slate-100 dark:border-slate-700 pt-4">
            <Button
              variant="primary"
              size="sm"
              isLoading={savingTool}
              disabled={!canEdit}
              data-testid="settings-cm-save"
              onClick={handleSaveTool}
            >
              <Save className="w-4 h-4 mr-2" />
              Save settings
            </Button>
          </div>
        </Card>
      )}

      {/* 2. Binding -------------------------------------------------------- */}
      <Card className="border-slate-200 dark:border-slate-700" data-testid="settings-cm-binding">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <ServerCog className="w-5 h-5 text-brand-primary" />
            <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Repository binding</h2>
          </div>
          {gitea === null ? (
            <span className="text-xs text-slate-500 dark:text-slate-400">Checking Gitea…</span>
          ) : gitea.configured ? (
            <span
              className="inline-flex items-center gap-1.5 rounded-full bg-emerald-50 px-2.5 py-1 text-xs font-semibold text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300"
              data-testid="settings-cm-gitea-pill"
            >
              <PlugZap className="w-3.5 h-3.5" />
              Gitea connected · {gitea.url}
            </span>
          ) : (
            <span
              className="inline-flex items-center gap-1.5 rounded-full bg-amber-50 px-2.5 py-1 text-xs font-semibold text-amber-700 dark:bg-amber-500/10 dark:text-amber-300"
              data-testid="settings-cm-gitea-pill"
            >
              <PlugZap className="w-3.5 h-3.5" />
              Gitea not configured — set GITEA_URL/GITEA_TOKEN
            </span>
          )}
        </div>
        <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
          Where this project&apos;s playbooks live. Leave the repository blank to keep configuring from the API.
        </p>

        <div className="mt-4 space-y-3">
          <label className="block">
            <span className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">Repository URL</span>
            <div className="mt-1 flex items-center gap-2">
              <Link2 className="w-4 h-4 text-slate-500 dark:text-slate-400" />
              <input
                type="text"
                value={repoUrl}
                disabled={!canEdit}
                data-testid="settings-cm-repo-url"
                onChange={(event) => setRepoUrl(event.target.value)}
                placeholder="https://gitea.internal/ops/web-stack.git"
                className="w-full min-h-[44px] rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-900 px-3 py-2 text-sm"
              />
            </div>
          </label>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <label className="block">
              <span className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">Branch</span>
              <div className="mt-1 flex items-center gap-2">
                <GitBranch className="w-4 h-4 text-slate-500 dark:text-slate-400" />
                <input
                  type="text"
                  value={repoBranch}
                  disabled={!canEdit}
                  data-testid="settings-cm-repo-branch"
                  onChange={(event) => setRepoBranch(event.target.value)}
                  placeholder="main"
                  className="w-full min-h-[44px] rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-900 px-3 py-2 text-sm"
                />
              </div>
            </label>
            <label className="block">
              <span className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">Subdirectory</span>
              <input
                type="text"
                value={repoSubdir}
                disabled={!canEdit}
                data-testid="settings-cm-repo-subdir"
                onChange={(event) => setRepoSubdir(event.target.value)}
                placeholder="ansible"
                className="mt-1 min-h-[44px] w-full rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-900 px-3 py-2 text-sm"
              />
            </label>
          </div>

          <div className="flex justify-start">
            <Button
              variant="secondary"
              size="sm"
              isLoading={probing}
              disabled={!canEdit}
              data-testid="settings-cm-repo-test"
              onClick={handleTestConnection}
            >
              Test connection
            </Button>
          </div>

          {probe && (
            <div
              className={`rounded-xl border px-3 py-2 text-sm ${
                probe.ok
                  ? 'border-emerald-200 bg-emerald-50/70 text-emerald-800 dark:border-emerald-500/40 dark:bg-emerald-500/10 dark:text-emerald-200'
                  : 'border-red-200 bg-red-50/70 text-red-700 dark:border-red-500/40 dark:bg-red-500/10 dark:text-red-200'
              }`}
              data-testid="settings-cm-repo-result"
            >
              <p className="font-semibold" data-testid="settings-cm-repo-summary">
                {probe.ok
                  ? 'Playable playbook found.'
                  : 'No playbook found at any probed path.'}
              </p>
              <ul className="mt-1 space-y-0.5 font-mono text-xs">
                {probe.probed.map((entry) => (
                  <li key={entry.path} className="flex items-center gap-2" data-testid="settings-cm-probe-entry">
                    {entry.found ? (
                      <Check className="w-3.5 h-3.5 text-emerald-600" />
                    ) : (
                      <X className="w-3.5 h-3.5 text-red-500" />
                    )}
                    {entry.path}
                  </li>
                ))}
              </ul>
            </div>
          )}

          <fieldset className="mt-2">
            <legend className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">
              Inventory source
            </legend>
            <div className="mt-1 inline-flex rounded-xl border border-slate-200 dark:border-slate-600 p-1">
              {(Object.keys(INVENTORY_MODE_LABELS) as InventoryMode[]).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  disabled={!canEdit}
                  aria-pressed={inventoryMode === mode}
                  data-testid={`settings-cm-inventory-mode-${mode}`}
                  onClick={() => setInventoryMode(mode)}
                  className={`min-h-[44px] flex items-center justify-center rounded-lg px-3 py-1.5 text-xs font-semibold transition disabled:cursor-not-allowed disabled:opacity-60 ${
                    inventoryMode === mode
                      ? 'bg-brand-primary text-white'
                      : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
                  }`}
                >
                  {INVENTORY_MODE_LABELS[mode].label}
                </button>
              ))}
            </div>
            <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
              {INVENTORY_MODE_LABELS[inventoryMode].hint}
            </p>
          </fieldset>

          {inventoryMode === 'manual' && (
            <label className="block">
              <span className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">Hosts</span>
              <textarea
                value={hostsText}
                disabled={!canEdit}
                rows={4}
                data-testid="settings-cm-hosts"
                onChange={(event) => setHostsText(event.target.value)}
                placeholder={'web1\nweb2, db1'}
                className="mt-1 w-full rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-900 px-3 py-2 font-mono text-xs"
              />
              <span className="mt-1 block text-xs text-slate-500 dark:text-slate-400">Comma or newline separated.</span>
            </label>
          )}

          <label className="block">
            <span className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">Secrets path</span>
            <div className="mt-1 flex items-center gap-2">
              <KeyRound className="w-4 h-4 text-slate-500 dark:text-slate-400" />
              <input
                type="text"
                value={secretRef}
                disabled={!canEdit}
                data-testid="settings-cm-secret-ref"
                onChange={(event) => setSecretRef(event.target.value)}
                placeholder="kv/iacgenie/prod"
                className="w-full min-h-[44px] rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-900 px-3 py-2 text-sm"
              />
            </div>
            <span className="mt-1 block text-xs text-slate-500 dark:text-slate-400">
              Vault/OpenBao KV <em>path</em>, e.g. `kv/iacgenie/prod` — never the value itself.
            </span>
          </label>
        </div>

        {canEdit && tool === 'none' && (
          <p
            className="mt-3 text-xs text-amber-700 dark:text-amber-300"
            data-testid="settings-cm-binding-needs-tool"
          >
            Choose a configuration manager before binding a repository.
          </p>
        )}
        <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 dark:border-slate-700 pt-4">
          <span className="text-xs text-slate-500 dark:text-slate-400" data-testid="settings-cm-last-saved">
            Last saved {formatDate(binding?.updated_at)}
          </span>
          <Button
            variant="primary"
            size="sm"
            isLoading={savingBinding}
            disabled={!canEdit || tool === 'none'}
            data-testid="settings-cm-save-binding"
            onClick={handleSaveBinding}
          >
            <Save className="w-4 h-4 mr-2" />
            Save binding
          </Button>
        </div>
      </Card>

      {/* 3. Recent runs ---------------------------------------------------- */}
      <Card className="border-slate-200 dark:border-slate-700" data-testid="settings-cm-runs">
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Recent runs</h2>
          <Button
            variant="ghost"
            size="sm"
            isLoading={loadingRuns}
            data-testid="settings-cm-refresh-runs"
            onClick={() => void loadRuns()}
          >
            <RefreshCw className="w-4 h-4 mr-2" />
            Refresh
          </Button>
        </div>

        {runs.length === 0 ? (
          <p className="mt-3 text-sm text-slate-500 dark:text-slate-400" data-testid="settings-cm-runs-empty">
            No runs yet — Configure/Verify run automatically during deploys once a tool is chosen.
          </p>
        ) : (
          <div className="overflow-x-auto">
          <table className="mt-3 w-full text-left text-sm">
            <thead className="text-xs uppercase text-slate-500 dark:text-slate-400">
              <tr>
                <th className="py-1 pr-3">Kind</th>
                <th className="py-1 pr-3">Status</th>
                <th className="py-1 pr-3">Exit</th>
                <th className="py-1">Created</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((run) => (
                <tr key={run.id} className="border-t border-slate-100 dark:border-slate-700">
                  <td className="py-1.5 pr-3">
                    <span className="rounded-full bg-slate-100 dark:bg-slate-800 px-2 py-0.5 text-xs font-semibold">
                      {run.kind}
                    </span>
                  </td>
                  <td className="py-1.5 pr-3">
                    <span className="inline-flex items-center gap-1.5 text-xs">
                      <span className={`h-2 w-2 rounded-full ${RUN_STATUS_DOT[run.status] ?? 'bg-slate-400'}`} />
                      {run.status}
                    </span>
                  </td>
                  <td className="py-1.5 pr-3 font-mono text-xs">{run.exit_code ?? '—'}</td>
                  <td className="py-1.5 text-xs text-slate-500 dark:text-slate-400">{formatDate(run.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        )}
      </Card>
    </div>
  );
};

export default CmSettingsPanel;
