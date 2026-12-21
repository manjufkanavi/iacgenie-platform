// SPDX-License-Identifier: MPL-2.0
/**
 * CmApplyConfirmModal — T6: confirmation gate for the CM requiresApproval
 * stages (ansible `deploy`, chef `converge`, puppet `apply`).
 *
 * Honesty rules (mirrors SimApplyConfirmModal's shell discipline):
 *   - Fixed overlay, role=dialog + aria-modal, Esc → onCancel, backdrop
 *     mousedown → onCancel. Nothing destructive: there is deliberately NO
 *     destroy/teardown entry point here (those flows stay in
 *     SimulatedApplySection's type-to-confirm/countdown).
 *   - SIM watermark badge in the header — every CM run lands in Floci/sandbox.
 *   - ansible offers a dry-run FIRST (`--check`); the "real run" path takes a
 *     SECOND step that names the hosts it will converge ("Run against: …").
 *   - chef/puppet confirm once, naming their simulated target.
 */
import React, { useEffect, useState } from 'react';
import { AlertTriangle, Loader2 } from 'lucide-react';
import { SimulatedWatermarkBadge, SIM_WATERMARK_TOKEN } from './SimulatedWatermarkBadge';

export type CmTool = 'ansible' | 'chef' | 'puppet';

export interface CmApplyConfirmModalProps {
  open: boolean;
  tool: CmTool;
  /** The requiresApproval stage id being confirmed (deploy/converge/apply). */
  stageId: string;
  /** ansible only — when false the safe dry-run option is not offered. Default true. */
  dryRunAvailable?: boolean;
  /** ansible only — inventory hosts named on the real-run second step. */
  hosts?: string[];
  busy?: boolean;
  onConfirmed: (choice: { dryRun: boolean }) => void;
  onCancel: () => void;
}

const TARGET_COPY: Record<CmTool, string> = {
  ansible: 'Converge the sandbox inventory with ansible-playbook.',
  chef: 'Converge the sandbox cookbook graph (chef-client local mode).',
  puppet: 'Apply catalog against the sandbox (puppet apply).',
};

const CONFIRM_LABEL: Record<CmTool, string> = {
  ansible: 'Run for real',
  chef: 'Converge (simulated)',
  puppet: 'Apply (simulated)',
};

const CmApplyConfirmModal: React.FC<CmApplyConfirmModalProps> = ({
  open,
  tool,
  stageId,
  dryRunAvailable = true,
  hosts = [],
  busy = false,
  onConfirmed,
  onCancel,
}) => {
  // Second step of the ansible real-run path: name the hosts before firing.
  const [realRunStep, setRealRunStep] = useState(false);

  useEffect(() => {
    if (!open) {
      setRealRunStep(false);
      return undefined;
    }
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onCancel();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, onCancel]);

  if (!open) return null;

  const hostList = hosts.filter((host) => typeof host === 'string' && host.trim().length > 0);
  const hostCopy =
    hostList.length > 0 ? `Run against: ${hostList.join(', ')}` : 'against the sandbox inventory';

  return (
    <div
      data-testid="cm-apply-confirm-modal"
      title={SIM_WATERMARK_TOKEN}
      role="dialog"
      aria-modal="true"
      aria-labelledby="cm-apply-confirm-title"
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 backdrop-blur-sm px-4"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onCancel();
      }}
    >
      <div className="w-full max-w-lg rounded-xl border border-amber-500/30 bg-white dark:bg-slate-900 shadow-2xl">
        {/* Header — SIM watermark lives HERE, same discipline as the tofu modal. */}
        <div className="flex items-start gap-2 px-4 pt-4">
          <div className="min-w-0">
            <h2 id="cm-apply-confirm-title" className="text-sm font-bold text-slate-800 dark:text-slate-100">
              Confirm {tool} {stageId}
            </h2>
            <div className="mt-1 flex items-center gap-2">
              <SimulatedWatermarkBadge compact />
              <p className="text-xs text-slate-500 dark:text-slate-400">
                Stage <span className="font-mono">{stageId}</span> · {tool}
              </p>
            </div>
          </div>
        </div>

        <div className="px-4 pt-3">
          <div className="flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2">
            <AlertCircleIcon />
            <p className="text-xs text-slate-600 dark:text-slate-300">
              {realRunStep ? (
                <>
                  Real run <strong>{hostCopy}</strong>. This is still the simulated sandbox — no
                  production targets are touched.
                </>
              ) : (
                TARGET_COPY[tool]
              )}
            </p>
          </div>
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-slate-200 dark:border-slate-800 mt-3 px-4 py-3">
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="px-3 py-1.5 text-xs font-semibold rounded-md border border-slate-200 dark:border-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 disabled:opacity-50 transition-colors"
          >
            Cancel
          </button>

          {tool === 'ansible' && !realRunStep ? (
            <>
              {dryRunAvailable && (
                <button
                  type="button"
                  data-testid="cm-apply-dry-run"
                  onClick={() => onConfirmed({ dryRun: true })}
                  disabled={busy}
                  className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md border border-emerald-500/40 text-emerald-600 dark:text-emerald-400 hover:bg-emerald-500/10 active:scale-95 transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  {busy ? <Loader2 size={12} className="animate-spin" /> : null}
                  Dry run (--check)
                </button>
              )}
              <button
                type="button"
                data-testid="cm-apply-real-run"
                onClick={() => setRealRunStep(true)}
                disabled={busy}
                className="px-3 py-1.5 text-xs font-semibold rounded-md bg-amber-500 text-white hover:bg-amber-600 active:scale-95 transition-all disabled:opacity-50 disabled:cursor-not-allowed"
              >
                Real run
              </button>
            </>
          ) : (
            <button
              type="button"
              data-testid="cm-apply-confirm"
              onClick={() => onConfirmed({ dryRun: false })}
              disabled={busy}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-amber-500 text-white hover:bg-amber-600 active:scale-95 transition-all disabled:opacity-50 disabled:cursor-not-allowed"
            >
              {busy ? <Loader2 size={12} className="animate-spin" /> : null}
              {realRunStep ? CONFIRM_LABEL.ansible : CONFIRM_LABEL[tool]}
            </button>
          )}
        </div>
      </div>
    </div>
  );
};

/** Tiny inline warning glyph (kept local so this file adds no new deps). */
const AlertCircleIcon: React.FC = () => (
  <AlertTriangle size={13} className="mt-0.5 shrink-0 text-amber-500" />
);

export default CmApplyConfirmModal;
