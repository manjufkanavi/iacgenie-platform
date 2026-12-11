// SPDX-License-Identifier: MPL-2.0
/**
 * Reattach hydration contract for usePipelineWebSocket.
 *
 * A page reload during HUMAN_REVIEW / CLARIFY used to leave the hook IDLE
 * forever: the backend only sent session_info for NON-active states, and the
 * hook ignored active frames entirely. Two authoritative hydration paths now
 * restore the gate WITHOUT waiting for a new state-changing event:
 *   (1) the WS `session_info` snapshot frame (active:true);
 *   (2) a one-shot REST fallback GET /api/workflow/{id}/status fired on open.
 * Live events must always win over a late snapshot (IDLE-only guard).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { usePipelineWebSocket } from '../hooks/usePipelineWebSocket';

class MockWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static instances: MockWebSocket[] = [];
  url: string;
  readyState = 1;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onclose: ((ev: any) => void) | null = null;
  onerror: ((ev: any) => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }
  send(data: string) { this.sent.push(data); }
  close() { this.readyState = 3; }
}

const svcMocks = vi.hoisted(() => ({
  getSessionStatus: vi.fn(),
  getSessionLogs: vi.fn(),
}));

// Everything else on workflowService stays REAL; only the two members the hook
// touches are doubled.
vi.mock('../services/workflowService', async () => {
  const actual = await vi.importActual<typeof import('../services/workflowService')>(
    '../services/workflowService'
  );
  return {
    ...actual,
    workflowService: {
      ...actual.workflowService,
      getSessionStatus: svcMocks.getSessionStatus,
      getSessionLogs: svcMocks.getSessionLogs,
    },
  };
});

const lastSocket = () => MockWebSocket.instances[MockWebSocket.instances.length - 1];
const openSocket = () => {
  const ws = lastSocket();
  act(() => { ws.onopen?.(); });
  return ws;
};
const pushFrame = (ws: MockWebSocket, obj: unknown) =>
  act(() => { ws.onmessage?.({ data: JSON.stringify(obj) }); });

describe('usePipelineWebSocket — session_info snapshot hydration', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test.' + 'a'.repeat(120) + '.sig');
    vi.stubGlobal('WebSocket', MockWebSocket);
    MockWebSocket.instances = [];
    svcMocks.getSessionStatus.mockReset().mockResolvedValue({ success: true, data: {} });
    svcMocks.getSessionLogs.mockReset().mockResolvedValue({ logs: [] });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('(1) WS snapshot frame hydrates the review gate', async () => {
    const { result } = renderHook(() => usePipelineWebSocket('sess-hr'));
    const ws = openSocket();

    pushFrame(ws, {
      type: 'session_info',
      session_id: 'sess-hr',
      timestamp: new Date().toISOString(),
      data: {
        active: true,
        status: 'human_review',
        message: 'Session is actively running',
        diagram_status: 'ready',
        diagram_artifact_key: 'artifacts/k',
      },
    });

    expect(result.current.rawStatus).toBe('HUMAN_REVIEW');
    expect(result.current.isHumanReview).toBe(true);
    expect(result.current.diagramState?.status).toBe('ready');
    expect(result.current.diagramState?.artifactKey).toBe('artifacts/k');
  });

  it('(2) REST fallback hydrates without ANY WS frame', async () => {
    svcMocks.getSessionStatus.mockResolvedValue({
      success: true,
      data: { session_id: 'sess-hr', state: 'HUMAN_REVIEW' },
    });

    const { result } = renderHook(() => usePipelineWebSocket('sess-hr'));
    openSocket();
    // Flush the getSessionStatus promise chain inside act.
    await act(async () => { await Promise.resolve(); });
    await act(async () => { await Promise.resolve(); });

    expect(svcMocks.getSessionStatus).toHaveBeenCalledWith('sess-hr');
    expect(result.current.rawStatus).toBe('HUMAN_REVIEW');
    expect(result.current.isHumanReview).toBe(true);
  });

  it('(3) inactive snapshot keeps the pre-existing completed mapping', () => {
    const { result } = renderHook(() => usePipelineWebSocket('sess-done'));
    const ws = openSocket();

    pushFrame(ws, { type: 'session_info', data: { active: false, status: 'completed' } });

    expect(result.current.rawStatus).toBe('COMPLETED');
  });

  it('(4) live events win over a late REST snapshot', async () => {
    svcMocks.getSessionStatus.mockResolvedValue({
      success: true,
      data: { session_id: 'sess-hr', state: 'HUMAN_REVIEW' },
    });

    const { result } = renderHook(() => usePipelineWebSocket('sess-hr'));
    const ws = lastSocket();
    // Observe a live transition FIRST (before the socket even opens), so the
    // REST response landing later is provably stale.
    pushFrame(ws, { type: 'phase_transition', data: { to_state: 'generating' } });
    expect(result.current.rawStatus).toBe('GENERATING');

    await act(async () => { ws.onopen?.(); });
    await act(async () => { await Promise.resolve(); });
    await act(async () => { await Promise.resolve(); });

    expect(result.current.rawStatus).toBe('GENERATING');
    expect(result.current.isHumanReview).toBe(false);
  });

  it('(5) clarify snapshot hydrates the clarify gate', () => {
    const { result } = renderHook(() => usePipelineWebSocket('sess-cl'));
    const ws = openSocket();

    pushFrame(ws, {
      type: 'session_info',
      data: { active: true, status: 'clarify', message: 'Session is actively running' },
    });

    expect(result.current.rawStatus).toBe('CLARIFY');
  });
});
