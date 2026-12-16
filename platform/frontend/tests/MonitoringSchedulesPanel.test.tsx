// SPDX-License-Identifier: MPL-2.0
/**
 * kanban t_9c9d8175 — Monitoring schedules panel behaviour.
 *
 * Setup mirrors `DriftAlertChannelsPanel.test.tsx`: the service is a hoisted
 * double (no fetch, no network) and the store is stubbed, so every assertion
 * is about BEHAVIOUR a user can observe:
 *
 *   1. `configured:false` is labelled as platform defaults BEFORE anyone edits;
 *   2. saving sends exactly the edited form fields — and NEVER `cm_adapters`
 *      (omission keeps the stored adapter set);
 *   3. a server 403 flips the panel to the read-only summary instead of
 *      re-inviting an action that cannot succeed;
 *   4. a visitor without edit access sees the posture in words, no controls;
 *   5. no project selected => an honest note, and the service is never called.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import MonitoringSchedulesPanel from '../components/MonitoringSchedulesPanel';
import { ApiRequestError } from '../services/authHeaders';
import toast from 'react-hot-toast';

const PROJECT = 'proj-alpha';

const monitoring = vi.hoisted(() => ({
  getSchedule: vi.fn(),
  saveSchedule: vi.fn(),
}));

const access = vi.hoisted(() => ({ hasProjectEditAccess: (): boolean => true }));

vi.mock('../services/monitoringService', () => ({
  __esModule: true,
  monitoringService: {
    getSchedule: (...args: unknown[]) => monitoring.getSchedule(...args),
    saveSchedule: (...args: unknown[]) => monitoring.saveSchedule(...args),
  },
  default: { getSchedule: (...args: unknown[]) => monitoring.getSchedule(...args) },
}));

vi.mock('../store/useAppStore', () => ({
  __esModule: true,
  useAppStore: (selector: (state: typeof access) => unknown) => selector(access),
}));

vi.mock('react-hot-toast', () => ({
  __esModule: true,
  default: { success: vi.fn(), error: vi.fn() },
}));

const STORED = {
  project_id: PROJECT,
  configured: true,
  cadence_hours: 24,
  jitter_minutes: 30,
  layers_enabled: { layer_a: true, layer_b: false, cm: false },
  cm_adapters: { ansible: true, chef: true, puppet: false },
  enabled: true,
  updated_at: '2026-03-01T12:00:00+00:00',
};

const renderPanel = (projectId: string = PROJECT) =>
  render(<MonitoringSchedulesPanel projectId={projectId} onClose={() => undefined} />);

beforeEach(() => {
  monitoring.getSchedule.mockReset();
  monitoring.saveSchedule.mockReset();
  access.hasProjectEditAccess = () => true;
  monitoring.getSchedule.mockResolvedValue(STORED);
  monitoring.saveSchedule.mockResolvedValue({ ...STORED, cadence_hours: 6 });
});

describe('MonitoringSchedulesPanel', () => {
  it('loads the stored schedule and renders the editable form', async () => {
    renderPanel();

    expect(screen.getByTestId('monitoring-loading')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId('monitoring-cadence')).toBeInTheDocument());
    expect(screen.getByTestId('monitoring-scope')).toHaveTextContent(PROJECT);
    expect(screen.getByTestId('monitoring-cadence')).toHaveValue(24);
    // A stored (configured:true) schedule shows NO defaults banner.
    expect(screen.queryByTestId('monitoring-defaults-banner')).not.toBeInTheDocument();
  });

  it('labels configured:false values as platform defaults and ships the mandated copy', async () => {
    monitoring.getSchedule.mockResolvedValue({ ...STORED, configured: false });
    renderPanel();

    await waitFor(() => expect(screen.getByTestId('monitoring-defaults-banner')).toBeInTheDocument());
    expect(screen.getByTestId('monitoring-defaults-banner')).toHaveTextContent(
      'This project has never declared a schedule',
    );
    expect(document.body.textContent).toContain(
      '10 minutes minimum; fractional allowed (maximum 168 hours / 7 days).',
    );
    expect(document.body.textContent).toContain('Jitter is ADDED to the interval');
  });

  it('saves the edited form WITHOUT cm_adapters (omission keeps the stored set)', async () => {
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('monitoring-cadence')).toBeInTheDocument());

    fireEvent.change(screen.getByTestId('monitoring-cadence'), { target: { value: '6' } });
    fireEvent.change(screen.getByTestId('monitoring-jitter'), { target: { value: '15' } });
    fireEvent.click(screen.getByTestId('monitoring-layer-b'));
    fireEvent.click(screen.getByTestId('monitoring-save'));

    await waitFor(() => expect(monitoring.saveSchedule).toHaveBeenCalledTimes(1));
    const [projectIdArg, bodyArg] = monitoring.saveSchedule.mock.calls[0];
    expect(projectIdArg).toBe(PROJECT);
    expect(bodyArg).toEqual({
      cadence_hours: 6,
      jitter_minutes: 15,
      layers_enabled: { layer_a: true, layer_b: true, cm: false },
      enabled: true,
    });
    expect(bodyArg).not.toHaveProperty('cm_adapters');
    expect(toast.success).toHaveBeenCalledWith('Monitoring schedule saved.');
  });

  it('flips to read-only when the server refuses the save with a 403', async () => {
    monitoring.saveSchedule.mockRejectedValue(
      new ApiRequestError(
        'Only project owners and admins can change monitoring schedules.',
        403,
        'MONITORING_MANAGER_REQUIRED',
      ),
    );
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('monitoring-save')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('monitoring-save'));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(
      'Only project owners and admins can change monitoring schedules.',
    ));
    await waitFor(() => expect(screen.getByTestId('monitoring-readonly')).toBeInTheDocument());
    expect(screen.queryByTestId('monitoring-save')).not.toBeInTheDocument();
  });

  it('shows the read-only posture — and no inputs — for visitors without edit access', async () => {
    access.hasProjectEditAccess = () => false;
    renderPanel();

    await waitFor(() => expect(screen.getByTestId('monitoring-readonly')).toBeInTheDocument());
    expect(document.body.textContent).toContain(
      'Only project owners and admins can change monitoring schedules. Current posture:',
    );
    expect(screen.queryByTestId('monitoring-cadence')).not.toBeInTheDocument();
    expect(screen.queryByTestId('monitoring-enabled')).not.toBeInTheDocument();
    expect(screen.queryByTestId('monitoring-save')).not.toBeInTheDocument();
  });

  it('renders the no-project note and never calls the service when nothing is selected', async () => {
    renderPanel('');

    await waitFor(() => expect(screen.getByTestId('monitoring-no-project')).toBeInTheDocument());
    expect(monitoring.getSchedule).not.toHaveBeenCalled();
  });
});
