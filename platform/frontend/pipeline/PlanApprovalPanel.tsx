// SPDX-License-Identifier: MPL-2.0
/**
 * Cards 5/6 — PLAN-APPROVAL gate review panel (approve→spec-loop fix).
 *
 * Rendered INSTEAD of the spec review panel when the backend reports
 * `pending_human_gate === 'plan_approval'`. Shows the pending OpenTofu plan
 * (resource summary + sha) and offers the SD1 two-step resume: this panel's
 * approve button calls the parent handler which registers the plan approval
 * (POST /api/tofu/<sid>/plan/approve) and THEN dispatches the workflow
 * resume (human-review/approve with action:"approve").
 */
import React, { useCallback, useEffect, useState } from 'react';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Spinner from '../ui/Spinner';
import { ShieldCheck } from 'lucide-react';
import {
  getTofuPlan,
  type TofuPlanResponse,
} from '../services/tofuPlanService';
import ConfigPreviewPanel from './ConfigPreviewPanel';

export interface PlanApprovalPanelProps {
  sessionId: string;
  /** SD1 two-step resume lives in the parent (plan approve → workflow resume). */
  onApprove: () => void;
  onAbort: () => void;
  isLoading?: boolean;
}

const shortHash = (hash?: string | null): string =>
  hash && hash.length >= 12 ? `${hash.slice(0, 12)}…` : hash || '';

const Stat: React.FC<{ label: string; value: number; tone?: string }> = ({
  label,
  value,
  tone = 'text-slate-700 dark:text-slate-200',
}) => (
  <div className="flex flex-col items-center rounded-lg border border-slate-200 dark:border-slate-700 px-3 py-2 min-w-[72px]">
    <span className={`text-lg font-bold ${tone}`}>{value}</span>
    <span className="text-[11px] uppercase tracking-wide text-slate-500">{label}</span>
  </div>
);

const PlanApprovalPanel: React.FC<PlanApprovalPanelProps> = ({
  sessionId,
  onApprove,
  onAbort,
  isLoading = false,
}) => {
  const [plan, setPlan] = useState<TofuPlanResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [regenerating, setRegenerating] = useState(false);

  const fetchPlan = useCallback(async () => {
    try {
      const resp = await getTofuPlan(sessionId);
      setPlan(resp);
      setLoadError(null);
    } catch (err) {
      console.debug('[plan-gate] plan fetch failed:', err);
      setLoadError(err instanceof Error ? err.message : String(err));
    }
  }, [sessionId]);

  /** Re-run the CM dry-run preview (GET ?force=1); mirrors fetchPlan errors. */
  const handleRegenerate = useCallback(async () => {
    setRegenerating(true);
    try {
      const resp = await getTofuPlan(sessionId, { force: true });
      setPlan(resp);
      setLoadError(null);
    } catch (err) {
      console.debug('[plan-gate] preview regeneration failed:', err);
      setLoadError(err instanceof Error ? err.message : String(err));
    } finally {
      setRegenerating(false);
    }
  }, [sessionId]);

  useEffect(() => {
    void fetchPlan();
  }, [fetchPlan]);

  const summary = plan?.resource_summary ?? plan?.plan?.resource_summary ?? null;
  // Composite envelopes carry review_mode + config_preview; legacy bodies never do.
  const isComposite =
    plan?.review_mode === 'composite' || plan?.config_preview !== undefined;

  return (
    <Card
      className="w-full max-w-3xl mx-auto"
      data-testid="plan-approval-panel"
    >
      <div className="p-5 space-y-4">
        <div className="flex items-center gap-2">
          <ShieldCheck size={18} className="text-brand-primary" />
          <h3 className="text-base font-semibold text-slate-900 dark:text-slate-100">
            Infrastructure Plan Approval Required
          </h3>
        </div>
        <p className="text-sm text-slate-600 dark:text-slate-300">
          The pipeline generated an OpenTofu plan and is waiting for your approval
          before applying anything. Approving here registers the plan approval and
          resumes the pipeline — no re-generation.
        </p>

        {loadError && (
          <div
            className="rounded-lg border border-amber-300 dark:border-amber-700 bg-amber-50 dark:bg-amber-900/20 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
            data-testid="plan-load-error"
          >
            Could not load the plan details: {loadError}
          </div>
        )}

        {!plan && !loadError && (
          <div className="flex items-center gap-2 text-sm text-slate-500" data-testid="plan-loading">
            <Spinner size="sm" /> Loading plan…
          </div>
        )}

        {plan && summary && (
          <div className="flex flex-wrap items-center gap-2" data-testid="plan-summary">
            <Stat label="add" value={summary.add} tone="text-emerald-600" />
            <Stat label="change" value={summary.change} tone="text-amber-600" />
            <Stat label="destroy" value={summary.destroy} tone="text-rose-600" />
            <Stat label="no-op" value={summary.no_op} />
            <Stat label="total" value={summary.total} />
          </div>
        )}

        {plan?.plan_sha256 && (
          <p className="text-xs text-slate-500" data-testid="plan-sha">
            Plan sha256: <code>{shortHash(plan.plan_sha256)}</code>
          </p>
        )}

        {isComposite && plan && (
          <ConfigPreviewPanel
            preview={plan.config_preview ?? null}
            onRegenerate={handleRegenerate}
            regenerating={regenerating}
          />
        )}

        <div className="flex items-center gap-3 pt-1">
          <Button
            variant="primary"
            size="sm"
            onClick={onApprove}
            disabled={isLoading || (!plan && !loadError)}
          >
            {isLoading ? 'Approving…' : 'Approve Plan & Continue'}
          </Button>
          <Button
            variant="secondary"
            size="sm"
            onClick={onAbort}
            disabled={isLoading}
          >
            Abort
          </Button>
        </div>
      </div>
    </Card>
  );
};

export default PlanApprovalPanel;
