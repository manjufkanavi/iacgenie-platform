// SPDX-License-Identifier: MPL-2.0
/**
 * Deployment Sandbox operations panel (kanban t_fbe99a95).
 *
 * The OPERATIONS surface for the CM deployment sandbox: deploy a generated
 * stack against throwaway containers, watch converge/verify verdicts, and tear
 * everything down. The ENABLE toggle lives in Settings ▸ Configuration
 * Management (`cm_sim_enabled`); the parent decides when to render this panel,
 * so the component stays dumb about settings.
 *
 * HONESTY REQUIREMENT: the SIMULATED badge renders unconditionally at the top
 * of the panel, next to every verdict. A sandbox result is never presented as
 * a real deploy — the badge is part of the layout, not a conditional garnish.
 */
import React, { useCallback, useEffect, useState } from 'react';
import { FlaskConical, Rocket, Trash2, ChevronDown, ChevronRight } from 'lucide-react';
import Card from '../ui/Card';
import Button from '../ui/Button';
import toast from 'react-hot-toast';
import {
  cmSandboxService,
  CmSandboxError,
  type SandboxDeployResult,
  type SandboxLogs,
  type SandboxStatus,
} from '../services/cmSandboxService';

interface SandboxPanelProps {
  projectId: string;
}

/** How many output lines the collapsible tail shows before truncating. */
const TAIL_LINE_LIMIT = 40;

/** Actionable hints for the backend's refusal codes (routers/cm.py). */
const REFUSAL_HINTS: Record<string, string> = {
  SANDBOX_DISABLED: 'Enable the sandbox in Settings ▸ Configuration Management first.',
  SIM_POLICY_REFUSED:
    'The selected sandbox profile cannot mutate anything — switch to "Containers as nodes" in settings, or run check-only.',
  NO_PLAYBOOK:
    'No playbook source found — bind a repository with an inline playbook, or pass playbooks in the deploy request.',
};

const exitBadgeClass = (exitCode: number | null | undefined): string =>
  exitCode === 0
    ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300'
    : 'bg-red-50 text-red-700 dark:bg-red-500/10 dark:text-red-300';

/** Truncate a log tail to its last N lines (display-only; nothing is lost). */
const truncateTail = (text: string | null | undefined): string => {
  if (!text) return '';
  const lines = text.split('\n');
  if (lines.length <= TAIL_LINE_LIMIT) return text;
  return [`… truncated to last ${TAIL_LINE_LIMIT} lines …`, ...lines.slice(-TAIL_LINE_LIMIT)].join('\n');
};

const SandboxPanel: React.FC<SandboxPanelProps> = ({ projectId }) => {
  const [nodeCount, setNodeCount] = useState<number>(1);
  const [image, setImage] = useState<string>('');
  const [deploying, setDeploying] = useState(false);
  const [tearingDown, setTearingDown] = useState(false);
  const [status, setStatus] = useState<SandboxStatus | null>(null);
  const [result, setResult] = useState<SandboxDeployResult | null>(null);
  const [lastRunLogs, setLastRunLogs] = useState<SandboxLogs | null>(null);
  const [tailOpen, setTailOpen] = useState(true);
  const [hint, setHint] = useState<string | null>(null);

  const loadStatus = useCallback(async () => {
    if (!projectId) return;
    try {
      const next = await cmSandboxService.status(projectId);
      setStatus(next);
      // Hydrate the persisted last run's output tail too; a missing run log
      // (404 RUN_NOT_FOUND) just leaves the tail empty — never fatal.
      if (next.last_run?.id) {
        try {
          setLastRunLogs(await cmSandboxService.logs(projectId, next.last_run.id));
        } catch {
          setLastRunLogs(null);
        }
      } else {
        setLastRunLogs(null);
      }
    } catch (error) {
      // A failed status read degrades to "no live data", never to a crash:
      // the deploy controls still work and report their own errors.
      toast.error(
        error instanceof Error ? error.message : 'Could not load sandbox status.',
      );
    }
  }, [projectId]);

  useEffect(() => {
    void loadStatus();
  }, [loadStatus]);

  const handleDeploy = async () => {
    if (!projectId || deploying) return;
    setDeploying(true);
    setHint(null);
    try {
      const body: { node_count?: number; image?: string } = { node_count: nodeCount };
      if (image.trim()) body.image = image.trim();
      const deployed = await cmSandboxService.deploy(projectId, body);
      setResult(deployed);
      setTailOpen(true);
      toast.success('Sandbox deploy finished — see the simulated verdict below.');
      await loadStatus();
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Sandbox deploy failed.';
      toast.error(message);
      if (error instanceof CmSandboxError && REFUSAL_HINTS[error.code]) {
        setHint(REFUSAL_HINTS[error.code]);
      } else {
        setHint(null);
      }
    } finally {
      setDeploying(false);
    }
  };

  const handleTeardown = async () => {
    if (!projectId || tearingDown) return;
    setTearingDown(true);
    try {
      // No session_id: sweep ALL sandbox sessions of this project.
      const removed = await cmSandboxService.teardown(projectId);
      toast.success(`Removed ${removed.removed} sandbox container${removed.removed === 1 ? '' : 's'}.`);
      setResult(null);
      await loadStatus();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Sandbox teardown failed.');
    } finally {
      setTearingDown(false);
    }
  };

  const clampNodeCount = (raw: string): number => {
    const parsed = Number.parseInt(raw, 10);
    if (Number.isNaN(parsed)) return 1;
    return Math.min(10, Math.max(1, parsed));
  };

  const containers = status?.containers ?? [];
  const lastRun = status?.last_run ?? null;
  const busy = deploying || tearingDown;

  return (
    <div className="space-y-6" data-testid="sandbox-panel">
      {/* Header + the honesty badge that never leaves ---------------------- */}
      <Card className="border-slate-200 dark:border-slate-700" data-testid="sandbox-header">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <FlaskConical className="w-5 h-5 text-brand-primary" />
            <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">
              Deployment Sandbox
            </h2>
          </div>
          <span
            className="inline-flex items-center rounded-full bg-amber-50 px-2.5 py-1 text-xs font-semibold uppercase tracking-wide text-amber-700 dark:bg-amber-500/10 dark:text-amber-300"
            data-testid="sandbox-simulated-badge"
          >
            Simulated
          </span>
        </div>
        <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
          Converge and verify a generated stack against throwaway sandbox containers.
          Never touches real nodes — every verdict below is{' '}
          <span className="font-semibold text-amber-700 dark:text-amber-300">SIMULATED</span>.
        </p>
      </Card>

      {/* Controls ----------------------------------------------------------- */}
      <Card className="border-slate-200 dark:border-slate-700" data-testid="sandbox-controls">
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <label className="block">
            <span className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">
              Node count (1–10)
            </span>
            <input
              type="number"
              min={1}
              max={10}
              value={nodeCount}
              disabled={busy}
              data-testid="sandbox-node-count"
              onChange={(event) => setNodeCount(clampNodeCount(event.target.value))}
              className="mt-1 min-h-[44px] w-full rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-900 px-3 py-2 text-sm"
            />
          </label>
          <label className="block">
            <span className="text-xs font-semibold uppercase text-slate-500 dark:text-slate-400">
              Image override (optional)
            </span>
            <input
              type="text"
              value={image}
              disabled={busy}
              data-testid="sandbox-image"
              placeholder={status?.policy?.image || "tool default"}
              onChange={(event) => setImage(event.target.value)}
              className="mt-1 min-h-[44px] w-full rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-900 px-3 py-2 text-sm"
            />
          </label>
        </div>

        {hint && (
          <p
            className="mt-3 rounded-xl border border-amber-200 bg-amber-50/70 px-3 py-2 text-sm text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200"
            data-testid="sandbox-hint"
          >
            {hint}
          </p>
        )}

        <div className="mt-4 flex flex-wrap items-center justify-end gap-2 border-t border-slate-100 dark:border-slate-700 pt-4">
          <Button
            variant="danger"
            size="sm"
            isLoading={tearingDown}
            disabled={busy || containers.length === 0}
            data-testid="sandbox-teardown-btn"
            onClick={handleTeardown}
          >
            <Trash2 className="w-4 h-4 mr-2" />
            Teardown All
          </Button>
          <Button
            variant="primary"
            size="sm"
            isLoading={deploying}
            disabled={busy}
            data-testid="sandbox-deploy-btn"
            onClick={handleDeploy}
          >
            <Rocket className="w-4 h-4 mr-2" />
            Deploy &amp; Verify
          </Button>
        </div>
      </Card>

      {/* Deploy result summary ---------------------------------------------- */}
      {result && (
        <Card className="border-slate-200 dark:border-slate-700" data-testid="sandbox-result">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-semibold text-slate-900 dark:text-slate-50">
              Last sandbox run
            </span>
            <span
              className={`inline-flex items-center rounded-full px-2.5 py-1 text-xs font-semibold ${exitBadgeClass(result.converge.exit_code)}`}
              data-testid="sandbox-result-converge"
            >
              converge exit {result.converge.exit_code ?? '—'}
            </span>
            <span
              className={`inline-flex items-center rounded-full px-2.5 py-1 text-xs font-semibold ${exitBadgeClass(result.verify.exit_code)}`}
              data-testid="sandbox-result-verify"
            >
              verify exit {result.verify.exit_code ?? '—'}
            </span>
            {result.report?.fidelity && (
              <span className="inline-flex items-center rounded-full bg-slate-100 px-2.5 py-1 text-xs font-semibold text-slate-700 dark:bg-slate-800 dark:text-slate-200">
                fidelity: {result.report.fidelity}
              </span>
            )}
            <span className="text-xs text-slate-500 dark:text-slate-400">
              {result.containers.length} container{result.containers.length === 1 ? '' : 's'} spawned
            </span>
          </div>

          <button
            type="button"
            className="mt-3 inline-flex items-center gap-1 text-xs font-semibold text-slate-600 hover:text-slate-900 dark:text-slate-300 dark:hover:text-slate-50"
            data-testid="sandbox-tail-toggle"
            onClick={() => setTailOpen((open) => !open)}
          >
            {tailOpen ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
            {tailOpen ? 'Hide output' : 'Show output'}
          </button>
          {tailOpen && (
            <pre
              className="mt-2 max-h-96 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-slate-100"
              data-testid="sandbox-output-tail"
            >
              {truncateTail(result.converge.output_tail)}
              {result.verify.output_tail
                ? `\n--- verify ---\n${truncateTail(result.verify.output_tail)}`
                : ''}
            </pre>
          )}
        </Card>
      )}

      {/* Active containers --------------------------------------------------- */}
      <Card className="border-slate-200 dark:border-slate-700" data-testid="sandbox-containers">
        <div className="flex items-center justify-between">
          <h3 className="text-base font-semibold text-slate-900 dark:text-slate-50">
            Active sandbox containers
          </h3>
          <span className="text-xs text-slate-500 dark:text-slate-400">
            {containers.length} running
          </span>
        </div>
        {containers.length === 0 ? (
          <p className="mt-2 text-sm text-slate-500 dark:text-slate-400">
            No sandbox containers alive — deploy above to spawn throwaway nodes.
          </p>
        ) : (
          <>
            <ul className="mt-3 divide-y divide-slate-100 dark:divide-slate-700">
              {containers.map((container) => (
                <li
                  key={container.name}
                  className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm"
                  data-testid="sandbox-container-row"
                >
                  <span className="font-mono text-xs text-slate-900 dark:text-slate-50">
                    {container.name}
                  </span>
                  <span className="text-xs text-slate-500 dark:text-slate-400">{container.image}</span>
                  <span className="text-xs text-slate-600 dark:text-slate-300">{container.status}</span>
                </li>
              ))}
            </ul>
            <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
              &quot;Teardown All&quot; removes every sandbox container for this project — there is no
              per-container removal.
            </p>
          </>
        )}
      </Card>

      {/* Last run (persisted) summary ---------------------------------------- */}
      {lastRun && (
        <Card className="border-slate-200 dark:border-slate-700" data-testid="sandbox-last-run">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-semibold text-slate-900 dark:text-slate-50">
              Persisted last run
            </span>
            <span
              className={`inline-flex items-center rounded-full px-2.5 py-1 text-xs font-semibold ${
                lastRun.status === 'succeeded'
                  ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300'
                  : lastRun.status === 'failed'
                    ? 'bg-red-50 text-red-700 dark:bg-red-500/10 dark:text-red-300'
                    : 'bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-200'
              }`}
              data-testid="sandbox-last-run-status"
            >
              {lastRun.status ?? 'unknown'}
            </span>
            <span
              className={`inline-flex items-center rounded-full px-2.5 py-1 text-xs font-semibold ${exitBadgeClass(lastRun.exit_code)}`}
            >
              exit {lastRun.exit_code ?? '—'}
            </span>
          </div>
          {lastRunLogs?.log_tail && (
            <details className="mt-3" data-testid="sandbox-last-run-tail">
              <summary className="cursor-pointer text-xs font-semibold text-slate-600 hover:text-slate-900 dark:text-slate-300 dark:hover:text-slate-50">
                Output tail
              </summary>
              <pre className="mt-2 max-h-96 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-slate-100">
                {truncateTail(lastRunLogs.log_tail)}
              </pre>
            </details>
          )}
        </Card>
      )}
    </div>
  );
};

export default SandboxPanel;