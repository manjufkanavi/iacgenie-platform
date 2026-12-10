// SPDX-License-Identifier: MPL-2.0
/**
 * F1.5 — the Configure/Verify stage panel.
 *
 * Pins the two behaviours that make the panel trustworthy rather than decorative:
 *   1. it shows the lines the BACKEND labelled with its stage (and keeps
 *      unlabelled ones rather than hiding output),
 *   2. its footer summarises the newest `cm_runs` row of the matching kind — or
 *      admits there is none.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import CmStagePanel from '../pipeline/CmStagePanel';
import { usePipelineStore } from '../store/usePipelineStore';

const cm = vi.hoisted(() => ({ listRuns: vi.fn() }));

vi.mock('../services/cmService', () => ({
  __esModule: true,
  cmService: { listRuns: (...args: unknown[]) => cm.listRuns(...args) },
}));

const SESSION = {
  id: 'sess-1',
  name: 'deploy',
  phase: 'configure' as const,
  status: 'running' as const,
  currentPhaseProgress: 40,
  startTime: '2026-12-10T00:00:00Z',
  elapsedSeconds: 12,
  retryCount: 0,
  errorCount: 0,
};

describe('CmStagePanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // jsdom implements no scrolling; LogViewer's auto-scroll asks for it on mount.
    Element.prototype.scrollIntoView = vi.fn();
    cm.listRuns.mockResolvedValue([
      {
        id: 'run-1',
        binding_id: 'bind-1',
        kind: 'converge',
        status: 'succeeded',
        exit_code: 0,
        summary: {},
        error: null,
      },
    ]);
    usePipelineStore.setState({
      activePipeline: SESSION,
      phaseHistory: [{ phase: 'configure', status: 'running', startedAt: SESSION.startTime }],
      pipelineLogs: [
        { timestamp: '2026-12-10T00:00:01Z', phase: 'configure', message: 'PLAY [web]', level: 'info', stage: 'configure' },
        { timestamp: '2026-12-10T00:00:02Z', phase: 'verify', message: 'bolt plan: 0 changes', level: 'info', stage: 'verify' },
        { timestamp: '2026-12-10T00:00:03Z', phase: 'apply', message: 'unlabelled line', level: 'info' },
      ],
    });
  });

  it('filters labelled output to its own stage and keeps unlabelled lines', async () => {
    render(<CmStagePanel stage="configure" projectId="proj-1" />);

    await waitFor(() => expect(screen.getByTestId('cm-stage-panel-configure')).toBeInTheDocument());
    expect(screen.getByText('PLAY [web]')).toBeInTheDocument();
    expect(screen.getByText('unlabelled line')).toBeInTheDocument();
    expect(screen.queryByText('bolt plan: 0 changes')).not.toBeInTheDocument();
    expect(screen.getByTestId('cm-stage-caption')).toHaveTextContent(/mutates targets/i);
  });

  it('summarises the newest run of the matching kind', async () => {
    render(<CmStagePanel stage="configure" projectId="proj-1" />);

    await waitFor(() => expect(cm.listRuns).toHaveBeenCalledWith('proj-1', 5));
    await waitFor(() => expect(screen.getByTestId('cm-stage-run-status')).toHaveTextContent('succeeded'));
    expect(screen.getByTestId('cm-stage-run-exit')).toHaveTextContent('exit 0');
  });

  it('admits when no run exists for the stage', async () => {
    cm.listRuns.mockResolvedValue([{ ...{}, id: 'run-9', binding_id: 'b', kind: 'verify', status: 'failed', exit_code: 2, summary: {}, error: 'boom' }] as never);

    render(<CmStagePanel stage="configure" projectId="proj-1" />);

    await waitFor(() => expect(screen.getByTestId('cm-stage-footer')).toHaveTextContent(/No converge run recorded yet/i));
  });
});
