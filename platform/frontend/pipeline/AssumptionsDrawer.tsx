// SPDX-License-Identifier: MPL-2.0
/**
 * Right-hand slide-over for a project's USAGE ASSUMPTIONS (EVOLUTION-PLAN F3.5).
 *
 * Why assumptions deserve their own surface: every dollar the Architect prints rests
 * on a handful of guesses (how many GB-seconds Lambda burns, how much sits in S3, how
 * much leaves the region). Editing those numbers is the difference between "trust this
 * estimate" and "shrug at it", so the editor exposes exactly the keys the pricing
 * resolver whitelists - nothing more, nothing invented. Values are sent back as the
 * JSON primitives the resolver expects (numbers stay numbers, `true` stays a boolean).
 *
 * HONESTY CONTRACT
 * ----------------
 * The backend answers `persisted: false` whenever no database is wired up: the values
 * validate and echo back but are NOT stored. That response is rendered as an explicit
 * warning instead of a cheerful "saved!", because a reviewer who reloads and finds the
 * old numbers back deserved to have been told. Cancelling likewise writes nothing.
 *
 * ACCESSIBILITY
 * -------------
 * role="dialog" + aria-modal, focus lands on the first editable field once the form
 * loads, Escape closes, and Tab cycles inside the sheet (same discipline as ui/Modal).
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { motion } from 'framer-motion';
import toast from 'react-hot-toast';
import { AlertTriangle, Calculator, Loader2, X } from 'lucide-react';
import clsx from 'clsx';
import { getAssumptions, putAssumptions } from '../services/costService';
import type { AssumptionsResponse } from '../services/costService';

/** Whitelisted keys, in the order an operator reasons about them. */
export const ASSUMPTION_FIELDS: Array<{ key: string; label: string; hint: string; kind: 'number' | 'flag' }> = [
  { key: 'lambda_gb_seconds_per_month', label: 'Lambda GB-seconds / month', hint: 'memory × duration billed together', kind: 'number' },
  { key: 'lambda_requests_per_month', label: 'Lambda requests / month', hint: 'invocation count', kind: 'number' },
  { key: 's3_gb_months', label: 'S3 GB-months', hint: 'average stored volume', kind: 'number' },
  { key: 's3_put_requests_per_month', label: 'S3 write requests / month', hint: 'PUT/POST/class-A traffic', kind: 'number' },
  { key: 'data_transfer_gb_per_month', label: 'Data transfer out (GB)', hint: 'egress volume leaving AWS', kind: 'number' },
  { key: 'nat_gateway_hourly', label: 'NAT gateway hourly', hint: 'flag: assume NAT gateways run continuously', kind: 'flag' },
  { key: 'ec2_instances', label: 'EC2 instances', hint: 'fleet size used by the sizing levers', kind: 'number' },
  { key: 's3_requests_per_month', label: 'S3 requests / month', hint: 'all-class request volume', kind: 'number' },
  { key: 'ebs_gb_months', label: 'EBS GB-months', hint: 'attached block storage', kind: 'number' },
  { key: 'data_transfer_out_gb', label: 'Data transfer out (resolver alias)', hint: 'native resolver spelling', kind: 'number' },
];

const FIELD_BY_KEY = new Map(ASSUMPTION_FIELDS.map((field) => [field.key, field]));

/** Turn a form string back into the JSON primitive the resolver expects. */
export const parseAssumptionValue = (raw: string): unknown => {
  const text = String(raw ?? '').trim();
  if (text === '') return '';
  const lowered = text.toLowerCase();
  if (lowered === 'true') return true;
  if (lowered === 'false') return false;
  const num = Number(text.replace(/[,_\s]/g, ''));
  return Number.isFinite(num) ? num : text;
};

const stringifyValue = (value: unknown): string => {
  if (value === null || value === undefined) return '';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  return String(value);
};

/** Known keys first (declared order), then anything the backend added. */
const orderKeys = (values: Record<string, unknown>): string[] => {
  const seen = new Set<string>();
  const ordered: string[] = [];
  ASSUMPTION_FIELDS.forEach((field) => {
    if (Object.prototype.hasOwnProperty.call(values, field.key)) {
      ordered.push(field.key);
      seen.add(field.key);
    }
  });
  Object.keys(values || {})
    .filter((key) => !seen.has(key))
    .sort()
    .forEach((key) => ordered.push(key));
  return ordered;
};

export interface AssumptionsDrawerProps {
  open: boolean;
  projectId: string;
  onClose: () => void;
  /** Fired after a successful PUT, with the values that were sent. */
  onSaved?: (values: Record<string, unknown>) => void;
}

export const AssumptionsDrawer: React.FC<AssumptionsDrawerProps> = ({
  open,
  projectId,
  onClose,
  onSaved,
}) => {
  const panelRef = useRef<HTMLDivElement | null>(null);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [keys, setKeys] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [notice, setNotice] = useState<AssumptionsResponse | null>(null);
  /** What the server handed us, so "Save*" can mean a real edit. */
  const [pristine, setPristine] = useState<Record<string, string>>({});

  const load = useCallback(async () => {
    if (!projectId) {
      setLoadError('Pick a project before editing usage assumptions.');
      return;
    }
    setLoading(true);
    setLoadError(null);
    try {
      const response = await getAssumptions(projectId);
      const values = response.values || {};
      const seeded = Object.keys(values).reduce<Record<string, string>>((accumulator, key) => {
        accumulator[key] = stringifyValue(values[key]);
        return accumulator;
      }, {});
      setKeys(orderKeys(values));
      setDraft(seeded);
      setPristine(seeded);
      setNotice(response);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      setLoadError(message);
      console.warn('[assumptions-drawer] load failed:', message);
    } finally {
      setLoading(false);
    }
  }, [projectId]);

  // A fresh read every time the sheet opens: somebody else may have pinned numbers.
  useEffect(() => {
    if (!open) return;
    setSaveError(null);
    void load();
  }, [open, load]);

  // Move focus into the sheet and keep it there while the sheet is open.
  useEffect(() => {
    if (!open) return;
    const panel = panelRef.current;
    const focusables = () =>
      Array.from(
        panel?.querySelectorAll<HTMLElement>(
          'input, button, [href], select, textarea, [tabindex]:not([tabindex="-1"])'
        ) || []
      ).filter((node) => !node.hasAttribute('disabled'));

    // Land on the first EDITABLE field once the form has loaded - parking focus on
    // the close button would make the sheet a dead end for keyboard users.
    const frame = window.requestAnimationFrame(() => {
      const firstInput = panel?.querySelector<HTMLInputElement>('input:not([disabled])');
      (firstInput || focusables()[0])?.focus();
    });

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        onClose();
        return;
      }
      if (event.key !== 'Tab') return;
      const nodes = focusables();
      if (!nodes.length) return;
      const first = nodes[0];
      const last = nodes[nodes.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };

    document.addEventListener('keydown', onKeyDown);
    return () => {
      window.cancelAnimationFrame(frame);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open, onClose, keys.length]);

  const handleChange = (key: string, value: string) => {
    setDraft((previous) => ({ ...previous, [key]: value }));
  };

  const handleSave = async () => {
    if (!projectId || saving) return;
    setSaving(true);
    setSaveError(null);
    const payload = keys.reduce<Record<string, unknown>>((accumulator, key) => {
      accumulator[key] = parseAssumptionValue(draft[key] ?? '');
      return accumulator;
    }, {});
    try {
      const response = await putAssumptions(projectId, payload);
      setNotice(response);
      setPristine(
        keys.reduce<Record<string, string>>((accumulator, key) => {
          accumulator[key] = draft[key] ?? '';
          return accumulator;
        }, {})
      );
      if (response.persisted === false) {
        toast.error('Assumptions validated but NOT saved — no database is connected.');
      } else {
        toast.success('Usage assumptions saved.');
      }
      onSaved?.(payload);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      setSaveError(message);
      toast.error(message);
    } finally {
      setSaving(false);
    }
  };

  const notPersisted = Boolean(notice) && notice?.persisted === false;
  const dirty = useMemo(
    () => keys.some((key) => (draft[key] ?? '') !== (pristine[key] ?? '')),
    [keys, draft, pristine]
  );

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50" data-testid="assumptions-drawer-layer">
      <div className="absolute inset-0 bg-slate-900/40" onClick={onClose} aria-hidden="true" />
      <motion.aside
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-label="Usage assumptions"
        data-testid="assumptions-drawer"
        initial={{ x: '100%' }}
        animate={{ x: 0 }}
        transition={{ type: 'tween', duration: 0.2 }}
        className="absolute right-0 top-0 flex h-full w-full max-w-md flex-col border-l border-slate-200 bg-white shadow-2xl dark:border-slate-700 dark:bg-slate-900"
      >
        <header className="flex items-start justify-between gap-3 border-b border-slate-200 px-5 py-4 dark:border-slate-700">
          <div>
            <h2 className="flex items-center gap-2 text-sm font-bold text-slate-900 dark:text-slate-50">
              <Calculator className="h-4 w-4 text-brand-primary" aria-hidden="true" />
              Usage assumptions
            </h2>
            <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
              Numbers the estimator plugs into the pricing resolver for project{' '}
              <span className="font-mono">{projectId || '—'}</span>.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close usage assumptions"
            data-testid="close-assumptions"
            className="rounded-full p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-600 dark:hover:bg-slate-800"
          >
            <X className="h-4 w-4" />
          </button>
        </header>

        <div className="flex-1 space-y-4 overflow-y-auto px-5 py-4">
          {notPersisted ? (
            <p
              data-testid="assumptions-not-persisted"
              className="flex items-start gap-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-xs font-semibold text-amber-800 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-300"
            >
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span>
                Not persisted — the backend echoed these values but wrote nothing.{' '}
                {notice?.note || 'Connect a database to keep them.'}
              </span>
            </p>
          ) : null}

          {loadError ? (
            <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950/30 dark:text-rose-300">
              <p data-testid="assumptions-error">{loadError}</p>
              <button
                type="button"
                onClick={() => void load()}
                aria-label="Retry loading usage assumptions"
                className="mt-1 font-bold underline"
              >
                Try again
              </button>
            </div>
          ) : null}

          {saveError ? (
            <p
              data-testid="assumptions-save-error"
              className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950/30 dark:text-rose-300"
            >
              {saveError}
            </p>
          ) : null}

          {loading ? (
            <p data-testid="assumptions-loading" className="flex items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              Reading usage assumptions…
            </p>
          ) : null}

          {!loading && !loadError && keys.length ? (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                void handleSave();
              }}
              className="space-y-3"
            >
              {keys.map((key) => {
                const field = FIELD_BY_KEY.get(key);
                const label = field?.label || key.replace(/_/g, ' ');
                return (
                  <label key={key} className="block">
                    <span className="block text-xs font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                      {label}
                    </span>
                    <input
                      type="text"
                      inputMode={field?.kind === 'flag' ? 'text' : 'decimal'}
                      value={draft[key] ?? ''}
                      onChange={(event) => handleChange(key, event.target.value)}
                      aria-label={label}
                      data-testid={`assumption-input-${key}`}
                      data-assumption-key={key}
                      className={clsx(
                        'mt-1 w-full rounded-lg border border-slate-200 bg-white px-3 py-2 font-mono text-xs text-slate-800',
                        'focus:border-brand-primary focus:outline-none focus:ring-1 focus:ring-brand-primary dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100'
                      )}
                    />
                    {field?.hint ? (
                      <span className="mt-0.5 block text-xs text-slate-500 dark:text-slate-400">{field.hint}</span>
                    ) : null}
                  </label>
                );
              })}
            </form>
          ) : null}

          {!loading && !loadError && !keys.length ? (
            <p className="text-xs text-slate-500 dark:text-slate-400">
              No usage assumptions are exposed for this project yet.
            </p>
          ) : null}
        </div>

        <footer className="flex items-center justify-end gap-2 border-t border-slate-200 px-5 py-3 dark:border-slate-700">
          <button
            type="button"
            onClick={onClose}
            aria-label="Cancel editing usage assumptions"
            data-testid="cancel-assumptions"
            className="rounded-lg border border-slate-200 px-3 py-2 text-xs font-bold text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={() => void handleSave()}
            disabled={saving || loading || Boolean(loadError) || !keys.length}
            aria-label="Save usage assumptions"
            data-testid="save-assumptions"
            className="rounded-lg bg-brand-primary px-3 py-2 text-xs font-bold text-white hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {dirty ? 'Save*' : 'Save'}
          </button>
        </footer>
      </motion.aside>
    </div>
  );
};

export default AssumptionsDrawer;
