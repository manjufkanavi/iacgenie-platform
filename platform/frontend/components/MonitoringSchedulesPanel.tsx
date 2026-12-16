// SPDX-License-Identifier: MPL-2.0
/**
 * Monitoring schedule panel (kanban t_9c9d8175) — when and how deeply a
 * project gets probed for drift.
 *
 * Slides over the Drift Inbox and mirrors DriftAlertChannelsPanel exactly:
 * header + scope line, loading / error+Retry / no-project states, then either
 * the editable form or a read-only summary. One project, one schedule:
 * cadence (hours), jitter (minutes, ADDITIVE to the interval), the enabled
 * flag, and the three detection layers.
 *
 * HONESTY RULES
 * -------------
 * - `configured:false` means the values on screen are PLATFORM DEFAULTS the
 *   project never chose; the banner says so before the operator edits them.
 * - `cm_adapters` is NEVER sent on save: omitting a key keeps the stored set
 *   (partial-update semantics), and this form does not edit adapters.
 * - Bounds are REJECTED client-side with a message, never silently clamped —
 *   the server owns the authoritative CHECK constraints.
 * - A 403 from the server degrades the form to the read-only summary rather
 *   than re-inviting an action that cannot succeed.
 */
import React, { useCallback, useEffect, useState } from 'react';
import toast from 'react-hot-toast';
import { X } from 'lucide-react';

import Button from '../ui/Button';
import { Skeleton } from '../ui/Skeleton';
import { monitoringService } from '../services/monitoringService';
import type { MonitoringSchedule } from '../services/monitoringService';
import { ApiRequestError } from '../services/authHeaders';
import { useAppStore } from '../store/useAppStore';

/** Server bounds (routers/monitoring.py); mirrored ONLY to reject, never clamp. */
const MIN_CADENCE_HOURS = 1 / 6; // 10 minutes
const MAX_CADENCE_HOURS = 168; // 7 days
const MAX_JITTER_MINUTES = 120;

interface MonitoringSchedulesPanelProps {
  /** Project whose schedule is being edited; '' disables the form (no scope). */
  projectId: string;
  onClose: () => void;
}

const MonitoringSchedulesPanel: React.FC<MonitoringSchedulesPanelProps> = ({
  projectId,
  onClose,
}) => {
  const hasProjectEditAccess = useAppStore((state) => state.hasProjectEditAccess);
  const canConfigure = hasProjectEditAccess(projectId);

  const [loadState, setLoadState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [loadError, setLoadError] = useState('');
  const [saving, setSaving] = useState(false);
  /** Set when the SERVER refuses despite the preview gate (403) — flip to read-only. */
  const [denied, setDenied] = useState(false);
  const [schedule, setSchedule] = useState<MonitoringSchedule | null>(null);

  const [enabled, setEnabled] = useState(true);
  const [cadenceHours, setCadenceHours] = useState('24');
  const [jitterMinutes, setJitterMinutes] = useState('30');
  const [layerA, setLayerA] = useState(true);
  const [layerB, setLayerB] = useState(false);
  const [cm, setCm] = useState(false);

  const applySchedule = useCallback((stored: MonitoringSchedule) => {
    setSchedule(stored);
    setEnabled(Boolean(stored.enabled));
    setCadenceHours(String(stored.cadence_hours));
    setJitterMinutes(String(stored.jitter_minutes));
    setLayerA(Boolean(stored.layers_enabled?.layer_a));
    setLayerB(Boolean(stored.layers_enabled?.layer_b));
    setCm(Boolean(stored.layers_enabled?.cm));
  }, []);

  const load = useCallback(async () => {
    if (!projectId) {
      setLoadState('ready');
      return;
    }
    setLoadState('loading');
    setLoadError('');
    try {
      const stored = await monitoringService.getSchedule(projectId);
      applySchedule(stored);
      setLoadState('ready');
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : 'unknown error');
      setLoadState('error');
    }
  }, [applySchedule, projectId]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleSave = async () => {
    const cadence = Number(cadenceHours);
    const jitter = Number(jitterMinutes);
    // Reject-with-message, never silent clamp: the server owns the bounds and
    // quietly rewriting the operator's number would hide the disagreement.
    if (!Number.isFinite(cadence) || cadence < MIN_CADENCE_HOURS || cadence > MAX_CADENCE_HOURS) {
      toast.error('Cadence must be between 10 minutes and 168 hours.');
      return;
    }
    if (!Number.isInteger(jitter) || jitter < 0 || jitter > MAX_JITTER_MINUTES) {
      toast.error('Jitter must be a whole number of minutes between 0 and 120.');
      return;
    }
    setSaving(true);
    try {
      // cm_adapters is DELIBERATELY omitted — omission keeps the stored set.
      const stored = await monitoringService.saveSchedule(projectId, {
        cadence_hours: cadence,
        jitter_minutes: jitter,
        layers_enabled: { layer_a: layerA, layer_b: layerB, cm },
        enabled,
      });
      applySchedule(stored);
      toast.success('Monitoring schedule saved.');
    } catch (err) {
      if (err instanceof ApiRequestError && err.status === 403) {
        toast.error(err.message);
        // Graceful flip: reload the truth and render the read-only summary.
        setDenied(true);
        void load();
      } else {
        toast.error(err instanceof Error ? err.message : 'Could not save the monitoring schedule.');
      }
    } finally {
      setSaving(false);
    }
  };

  const readOnly = denied || !canConfigure;
  const activeLayers = [
    layerA ? 'Layer A' : null,
    layerB ? 'Layer B' : null,
    cm ? 'CM' : null,
  ].filter(Boolean);

  return (
    <div
      className="fixed inset-0 bg-black/60 z-40 transition-opacity"
      data-testid="monitoring-overlay"
      onClick={onClose}
    >
      <div
        className="fixed inset-y-0 right-0 w-full max-w-xl bg-white dark:bg-slate-900 z-50 shadow-2xl overflow-y-auto"
        data-testid="monitoring-panel"
        onClick={(mouseEvent) => mouseEvent.stopPropagation()}
      >
        <div className="flex items-center justify-between p-4 border-b border-slate-200 dark:border-slate-700">
          <div>
            <h2 className="text-lg font-bold text-slate-900 dark:text-slate-50">
              Monitoring schedule
            </h2>
            <p
              className="text-xs text-slate-500 dark:text-slate-400"
              data-testid="monitoring-scope"
            >
              Scope: {projectId || '(no project selected)'}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            data-testid="monitoring-close"
            aria-label="Close monitoring schedule"
            className="p-2 rounded-full text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 focus:outline-none focus:ring-2 focus:ring-brand-primary"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <div className="p-6 space-y-6">
          {loadState === 'loading' ? (
            <div className="space-y-3" data-testid="monitoring-loading" role="status">
              <Skeleton className="h-5 w-40" />
              <Skeleton className="h-5 w-full" />
              <Skeleton className="h-5 w-2/3" />
            </div>
          ) : loadState === 'error' ? (
            <div className="space-y-3" data-testid="monitoring-error" role="alert">
              <p className="text-sm font-semibold text-red-600 dark:text-red-400">
                Couldn&apos;t load the monitoring schedule ({loadError}).
              </p>
              <Button variant="secondary" size="sm" onClick={() => void load()}>
                Retry
              </Button>
            </div>
          ) : !projectId ? (
            <p
              className="text-sm text-slate-600 dark:text-slate-300"
              data-testid="monitoring-no-project"
            >
              Select a project first — a monitoring schedule is scoped to one project.
            </p>
          ) : readOnly ? (
            <div className="space-y-3" data-testid="monitoring-readonly">
              {denied ? (
                <p className="text-sm text-amber-700 dark:text-amber-300">
                  The server declined your last change — showing the stored schedule.
                </p>
              ) : null}
              <p className="text-sm text-slate-600 dark:text-slate-300">
                Only project owners and admins can change monitoring schedules. Current posture:
              </p>
              <ul className="text-sm text-slate-700 dark:text-slate-200 list-disc pl-5 space-y-1">
                <li>Enabled: {enabled ? 'on' : 'off'}</li>
                <li>Cadence: every {cadenceHours} hour(s)</li>
                <li>Jitter: up to {jitterMinutes} minute(s) added</li>
                <li>
                  Layers:{' '}
                  {activeLayers.length > 0 ? activeLayers.join(', ') : 'none — nothing will run'}
                </li>
                <li>
                  Provenance:{' '}
                  {schedule?.configured === false
                    ? 'platform defaults (never declared)'
                    : 'explicitly stored'}
                </li>
              </ul>
            </div>
          ) : (
            <>
              {schedule?.configured === false ? (
                <p
                  className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-800 dark:border-amber-700 dark:bg-amber-900/30 dark:text-amber-200"
                  data-testid="monitoring-defaults-banner"
                  role="status"
                >
                  This project has never declared a schedule — you are seeing the platform
                  defaults (daily ± 30 min, Layer A only). Saving creates an explicit schedule.
                </p>
              ) : null}

              <fieldset className="space-y-2" data-testid="monitoring-enabled-group">
                <legend className="text-sm font-semibold text-slate-700 dark:text-slate-300">
                  Schedule
                </legend>
                <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-300">
                  <input
                    type="checkbox"
                    data-testid="monitoring-enabled"
                    checked={enabled}
                    onChange={(mouseEvent) => setEnabled(mouseEvent.target.checked)}
                  />
                  Monitoring enabled for this project
                </label>
                <div className="grid grid-cols-2 gap-4">
                  <div>
                    <label
                      htmlFor="monitoring-cadence"
                      className="block text-sm font-medium text-slate-700 dark:text-slate-300 mb-1.5"
                    >
                      Cadence (hours)
                    </label>
                    <input
                      id="monitoring-cadence"
                      data-testid="monitoring-cadence"
                      type="number"
                      min={MIN_CADENCE_HOURS}
                      max={MAX_CADENCE_HOURS}
                      step="any"
                      value={cadenceHours}
                      onChange={(mouseEvent) => setCadenceHours(mouseEvent.target.value)}
                      className="w-full bg-white border border-slate-300 rounded-lg py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
                    />
                    <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                      10 minutes minimum; fractional allowed (maximum 168 hours / 7 days).
                    </p>
                  </div>
                  <div>
                    <label
                      htmlFor="monitoring-jitter"
                      className="block text-sm font-medium text-slate-700 dark:text-slate-300 mb-1.5"
                    >
                      Jitter (minutes)
                    </label>
                    <input
                      id="monitoring-jitter"
                      data-testid="monitoring-jitter"
                      type="number"
                      min={0}
                      max={MAX_JITTER_MINUTES}
                      step={1}
                      value={jitterMinutes}
                      onChange={(mouseEvent) => setJitterMinutes(mouseEvent.target.value)}
                      className="w-full bg-white border border-slate-300 rounded-lg py-2 px-3 text-sm dark:bg-slate-800 dark:border-slate-600"
                    />
                    <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                      Jitter is ADDED to the interval — with the default 30-minute jitter, a
                      10-minute cadence fires every 10–40 minutes.
                    </p>
                  </div>
                </div>
              </fieldset>

              <fieldset className="space-y-2" data-testid="monitoring-layers-group">
                <legend className="text-sm font-semibold text-slate-700 dark:text-slate-300">
                  Detection layers
                </legend>
                <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-300">
                  <input
                    type="checkbox"
                    data-testid="monitoring-layer-a"
                    checked={layerA}
                    onChange={(mouseEvent) => setLayerA(mouseEvent.target.checked)}
                  />
                  Layer A — OpenTofu refresh-only probe (main sweep)
                </label>
                <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-300">
                  <input
                    type="checkbox"
                    data-testid="monitoring-layer-b"
                    checked={layerB}
                    onChange={(mouseEvent) => setLayerB(mouseEvent.target.checked)}
                  />
                  Layer B — Shadow-infrastructure detection (hourly cloud inventory
                  reconciliation)
                </label>
                <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-300">
                  <input
                    type="checkbox"
                    data-testid="monitoring-layer-cm"
                    checked={cm}
                    onChange={(mouseEvent) => setCm(mouseEvent.target.checked)}
                  />
                  CM — Configuration-management drift events (Chef / Puppet / Ansible)
                </label>
              </fieldset>

              <div className="flex gap-2 pt-2 border-t border-slate-200 dark:border-slate-700">
                <Button
                  variant="primary"
                  size="sm"
                  data-testid="monitoring-save"
                  isLoading={saving}
                  onClick={() => void handleSave()}
                >
                  Save
                </Button>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
};

export default MonitoringSchedulesPanel;
