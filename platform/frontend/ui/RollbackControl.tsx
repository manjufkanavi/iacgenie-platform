// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertCircle, AlertTriangle, RotateCcw } from 'lucide-react';
import toast from 'react-hot-toast';
import Modal from './Modal';
import { listRollbackArtifacts, rollbackTofuSession } from '../services/rollbackService';
import type { RollbackArtifact, RollbackResult } from '../services/rollbackService';

/**
 * F7.9 — the one-click ROLLBACK entry point for a connected tofu session.
 *
 * What an operator is really asking: "this apply went wrong — can I go back?"
 * The honest answer has three parts and all three live in this dialog:
 *
 *  1. WHICH POINT? Only artifacts that can actually be restored are offered:
 *     `purpose === 'pre_apply'`, `state_present` and not already consumed
 *     (`rolled_back_at === null`). Newest first, newest pre-selected. A session
 *     with none gets the truthful "one is captured before every approved apply"
 *     line and a disabled confirm — never a dead button with no explanation.
 *  2. WHAT IT DOES TO ME? The danger block is ALWAYS visible: the live state and
 *     code are snapshotted first (the server's `pre_restore` safety backup), the
 *     plan approval is revoked, plan + approve must be re-run before the next
 *     apply — and infrastructure that already changed is NOT reverted.
 *  3. DID IT WORK? Success reports the server's outcome; every refusal repeats
 *     the server's OWN sentence verbatim (including the 503 safety-net gate
 *     reason) instead of softening it into a generic "something went wrong".
 *
 * Transport lives in `services/rollbackService`; failures are surfaced through
 * `RollbackError.message`, which already carries the HTTP status + server detail.
 */

export interface RollbackControlProps {
  sessionId: string;
  /** True while a stage/apply is in flight — a rollback must not race one. */
  disabled?: boolean;
  onRolledBack?: (result: RollbackResult) => void;
}

type LoadPhase = 'idle' | 'loading' | 'ready' | 'error';

const TITLE_TOOLTIP = 'Restore state + code from a pre-apply snapshot';

const WARNING_COPY =
  'This restores the OpenTofu state and code from the selected snapshot. Your CURRENT ' +
  'state and code are backed up first (safety snapshot), the plan approval is revoked, ' +
  'and you must re-run plan + approve before the next apply. Infrastructure already ' +
  'changed is NOT reverted automatically.';

const EMPTY_COPY =
  'No rollback points yet — one is captured automatically before every approved apply.';

const SUCCESS_TOAST = 'Rollback complete — re-plan and approve before applying again.';

const TRIGGER_CLASSNAME =
  'flex items-center gap-1.5 px-2.5 py-1.5 text-[11px] font-semibold rounded-md border ' +
  'border-red-300 dark:border-red-900/60 text-red-600 dark:text-red-400 ' +
  'hover:bg-red-50 dark:hover:bg-red-950/20 transition-all active:scale-95 disabled:opacity-50';

const CANCEL_CLASSNAME =
  'px-3 py-1.5 text-xs font-bold rounded-md border border-slate-300 dark:border-slate-700 ' +
  'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 ' +
  'disabled:opacity-50 transition-all';

const CONFIRM_CLASSNAME =
  'px-3 py-1.5 text-xs font-bold rounded-md bg-red-600 text-white hover:bg-red-700 ' +
  'dark:bg-red-500 dark:hover:bg-red-400 disabled:opacity-50 active:scale-95 transition-all';

/** Local-time stamp for an option row (raw string survives an unparsable value). */
const formatStamp = (value?: string | null): string => {
  if (!value) return '—';
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return String(value);
  return parsed.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
};

/** `#seq · when · N code file(s) · X KiB state` — everything an eye needs to choose. */
const optionLine = (artifact: RollbackArtifact): string => {
  const statePart = artifact.state_size_bytes
    ? ` · ${(artifact.state_size_bytes / 1024).toFixed(1)} KiB state`
    : '';
  return `#${artifact.artifact_seq} · ${formatStamp(artifact.created_at)} · ${artifact.code_file_count} code file(s)${statePart}`;
};

const optionDomId = (artifactId: string): string => `rollback-point-${artifactId}`;

const RollbackControl: React.FC<RollbackControlProps> = ({
  sessionId,
  disabled = false,
  onRolledBack,
}) => {
  const [open, setOpen] = useState(false);
  const [phase, setPhase] = useState<LoadPhase>('idle');
  const [artifacts, setArtifacts] = useState<RollbackArtifact[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  /** Guards against a slow list resolving after the operator closed/reopened. */
  const requestIdRef = useRef(0);

  /** Selectable = restorable. Everything else stays off the menu entirely. */
  const selectable = useMemo(
    () =>
      artifacts.filter(
        (artifact) =>
          artifact.purpose === 'pre_apply' &&
          artifact.state_present === true &&
          artifact.rolled_back_at === null
      ),
    [artifacts]
  );

  const loadPoints = useCallback(async (): Promise<void> => {
    if (!sessionId) return;
    const requestId = requestIdRef.current + 1;
    requestIdRef.current = requestId;
    setPhase('loading');
    setLoadError(null);
    try {
      const rows = await listRollbackArtifacts(sessionId);
      if (requestIdRef.current !== requestId) return;
      setArtifacts(rows);
      setPhase('ready');
    } catch (err) {
      if (requestIdRef.current !== requestId) return;
      setArtifacts([]);
      setLoadError(err instanceof Error ? err.message : String(err));
      setPhase('error');
    }
  }, [sessionId]);

  // Opening the sheet ALWAYS re-reads: a destructive choice must not be based on
  // a list cached from before somebody else consumed a point.
  useEffect(() => {
    if (!open) return undefined;
    void loadPoints();
    return undefined;
  }, [open, loadPoints]);

  // Default selection follows the newest selectable row; a stale pick (consumed
  // meanwhile) falls back rather than submitting an unusable id.
  useEffect(() => {
    if (selectable.length === 0) {
      if (selectedId !== null) setSelectedId(null);
      return;
    }
    if (!selectable.some((artifact) => artifact.id === selectedId)) {
      setSelectedId(selectable[0].id);
    }
  }, [selectable, selectedId]);

  const requestClose = useCallback((): void => {
    // Mid-flight the sheet must not vanish: the restore is already committed.
    if (pending) return;
    setOpen(false);
  }, [pending]);

  const handleConfirm = useCallback(async (): Promise<void> => {
    if (!sessionId || !selectedId || pending) return;
    setPending(true);
    setActionError(null);
    try {
      const result = await rollbackTofuSession(sessionId, { artifactId: selectedId });
      toast.success(SUCCESS_TOAST);
      setOpen(false);
      if (onRolledBack) onRolledBack(result);
    } catch (err) {
      // The server's sentence, verbatim — a refusal is information, not noise.
      const message = err instanceof Error ? err.message : String(err);
      setActionError(message);
      toast.error(message);
    } finally {
      setPending(false);
    }
  }, [onRolledBack, pending, selectedId, sessionId]);

  const canConfirm = phase === 'ready' && !pending && Boolean(selectedId) && selectable.length > 0;

  return (
    <>
      <button
        type="button"
        onClick={() => {
          setActionError(null);
          setOpen(true);
        }}
        disabled={disabled || !sessionId}
        title={TITLE_TOOLTIP}
        className={TRIGGER_CLASSNAME}
        data-testid="rollback-open-button"
      >
        <RotateCcw size={13} aria-hidden="true" />
        Rollback…
      </button>

      <Modal
        isOpen={open}
        onClose={requestClose}
        title="Rollback to a pre-apply snapshot"
        subtitle={sessionId ? `Session ${sessionId}` : undefined}
        size="lg"
        closeOnBackdrop={!pending}
        data-testid="rollback-control-dialog"
      >
        <div className="space-y-4">
          {/* Always-visible danger disclosure — the cost of saying yes. */}
          <div className="flex items-start gap-2 rounded-lg border border-red-300 dark:border-red-900/60 bg-red-50 dark:bg-red-950/20 px-3 py-2">
            <AlertTriangle
              size={14}
              aria-hidden="true"
              className="mt-0.5 shrink-0 text-red-600 dark:text-red-400"
            />
            <p className="text-[11px] leading-relaxed text-red-700 dark:text-red-300">
              {WARNING_COPY}
            </p>
          </div>

          {/* Status region: loading / failure, announced politely. */}
          <div aria-live="polite" className="text-xs">
            {phase === 'loading' && (
              <p className="text-slate-500 dark:text-slate-400">Loading rollback points…</p>
            )}
            {phase === 'error' && (
              <div className="flex items-start gap-2 rounded-lg border border-red-300 dark:border-red-900/60 bg-red-50 dark:bg-red-950/20 px-3 py-2 text-red-600 dark:text-red-400">
                <AlertCircle size={14} aria-hidden="true" className="mt-0.5 shrink-0" />
                <span className="min-w-0 flex-1 font-mono break-words">
                  {loadError || 'Could not load the rollback points.'}
                </span>
                <button
                  type="button"
                  onClick={() => {
                    void loadPoints();
                  }}
                  className="shrink-0 font-bold underline"
                >
                  Retry
                </button>
              </div>
            )}
          </div>

          {phase === 'ready' && selectable.length === 0 && (
            <p className="text-xs text-slate-500 dark:text-slate-400">{EMPTY_COPY}</p>
          )}

          {phase === 'ready' && selectable.length > 0 && (
            <fieldset className="space-y-1.5" disabled={pending}>
              <legend className="text-[11px] font-semibold text-slate-500 dark:text-slate-400">
                Rollback points (newest first)
              </legend>
              <ul className="space-y-1.5">
                {selectable.map((artifact) => (
                  <li key={artifact.id}>
                    <label
                      htmlFor={optionDomId(artifact.id)}
                      className="flex items-start gap-2 rounded-md border border-slate-200 dark:border-slate-800 px-3 py-2 text-xs text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800/60 cursor-pointer"
                    >
                      <input
                        id={optionDomId(artifact.id)}
                        type="radio"
                        name="rollback-point"
                        value={artifact.id}
                        checked={selectedId === artifact.id}
                        onChange={() => setSelectedId(artifact.id)}
                        className="mt-0.5 shrink-0"
                      />
                      <span className="min-w-0 font-mono break-words">
                        {optionLine(artifact)}
                      </span>
                    </label>
                  </li>
                ))}
              </ul>
            </fieldset>
          )}

          {/* The server's refusal, kept open so nothing is lost by dismissing it. */}
          {actionError && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-red-300 dark:border-red-900/60 bg-red-50 dark:bg-red-950/20 px-3 py-2 text-xs text-red-600 dark:text-red-400"
            >
              <AlertCircle size={14} aria-hidden="true" className="mt-0.5 shrink-0" />
              <span className="min-w-0 flex-1 font-mono break-words">{actionError}</span>
            </div>
          )}

          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={requestClose}
              disabled={pending}
              className={CANCEL_CLASSNAME}
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={() => {
                void handleConfirm();
              }}
              disabled={!canConfirm}
              className={CONFIRM_CLASSNAME}
              data-testid="rollback-confirm-button"
            >
              {pending ? 'Rolling back…' : 'Rollback now'}
            </button>
          </div>
        </div>
      </Modal>
    </>
  );
};

export default RollbackControl;
