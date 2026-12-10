// SPDX-License-Identifier: MPL-2.0
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import {
  REPAIR_MAX_ATTEMPTS_PER_STAGE,
  useTofuStages,
} from './useTofuStages';
import type { TofuStageLogEntry } from './useTofuStages';

// ---------------------------------------------------------------------------
// Harness copied from useTofuStages.test.tsx so both files share one mocking style
// ---------------------------------------------------------------------------

const BASE_RESULT = {
  attempt: 1,
  stdout_tail: '',
  stderr_tail: '',
  diagnostics: [],
  artifacts: {},
  log_ref: '/workspace/sandboxes/_logs/sess-1/tofu_validate.log',
  session_id: 'sess-1',
  files_saved: 0,
};

const VALIDATE_BROKEN = {
  ...BASE_RESULT,
  stage: 'validate',
  exit_code: 1,
  ok: false,
  duration_ms: 42,
  diagnostics: [
    {
      severity: 'error',
      message: 'Reference to undeclared input variable',
      file: 'zz_undefined.tf',
      line: 2,
      column: 11,
      snippet: '  value = var.this_variable_does_not_exist',
    },
  ],
};

const VALIDATE_REPAIRED = {
  ...BASE_RESULT,
  stage: 'validate',
  exit_code: 0,
  ok: true,
  duration_ms: 27,
  stdout_tail: '{"format_version":"1.0","valid":true}',
};

const STATUS_BODY = {
  session_id: 'sess-1',
  workspace_exists: true,
  file_count: 1,
  files: ['main.tf'],
  last_stage: null,
  runs: [],
  snapshots: [],
};

const jsonOk = (obj: unknown, status = 200) =>
  Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (h: string) => (h === 'Retry-After' ? '30' : null) },
    json: () => Promise.resolve(obj),
  }) as Promise<Response>;

interface RecordedCall {
  url: string;
  method: string;
  body: Record<string, unknown>;
}

const buildFetch = (
  responder?: (url: string, init: RequestInit | undefined) => Promise<Response>
) => {
  const calls: RecordedCall[] = [];
  const impl = vi.fn((url: string, init?: RequestInit) => {
    let rawBody = '';
    let parsed: Record<string, unknown> = {};
    try {
      rawBody = typeof init?.body === 'string' ? init.body : '';
      parsed = rawBody ? (JSON.parse(rawBody) as Record<string, unknown>) : {};
    } catch {
      parsed = {};
    }
    calls.push({ url, method: (init?.method || 'GET').toUpperCase(), body: parsed });
    return (responder || defaultResponder)(url, init);
  });
  return { calls, get posts() { return calls.filter((call) => call.method === 'POST'); }, responder: impl };
};

const defaultResponder = (url: string): Promise<Response> => {
  if (url.endsWith('/status')) return jsonOk(STATUS_BODY);
  return jsonOk({ ...BASE_RESULT, stage: url.split('/').pop(), exit_code: 0, ok: true, duration_ms: 1 });
};

class SocketStub {
  static instances: SocketStub[] = [];
  url: string;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;

  constructor(url: string) {
    this.url = url;
    SocketStub.instances.push(this);
  }

  send(): void {
    // receive-only mirror
  }

  close(): void {
    // no-op
  }
}

const sendFrame = (socket: SocketStub, payload: Record<string, unknown>) => {
  act(() => {
    socket.onmessage?.({ data: JSON.stringify(payload) });
  });
};

describe('useTofuStages (VFY-1.4 additive surface)', () => {
  let logs: TofuStageLogEntry[];

  const renderTofu = () =>
    renderHook(() =>
      useTofuStages({
        sessionId: 'sess-1',
        getFiles: () => [{ path: 'main.tf', content: 'resource "null_resource" "one" {}\n' }],
        onLog: (entry) => {
          logs.push(entry);
        },
      })
    );

  beforeEach(() => {
    localStorage.setItem('iacgenie_token', 'test-token');
    logs = [];
    SocketStub.instances = [];
    vi.stubGlobal('fetch', buildFetch().responder);
    vi.stubGlobal('WebSocket', SocketStub);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
    delete (globalThis as { WebSocket?: unknown }).WebSocket;
  });

  it('publishes the failing REST body through diagnostics and lastResults', async () => {
    const harness = buildFetch((url) =>
      url.endsWith('/validate') ? jsonOk(VALIDATE_BROKEN) : defaultResponder(url)
    );
    vi.stubGlobal('fetch', harness.responder);
    const { result } = renderTofu();

    await act(async () => {
      await result.current.runStage('format');
    });
    await act(async () => {
      await result.current.runStage('init');
    });
    await act(async () => {
      await result.current.runStage('validate');
    });

    expect(result.current.diagnostics).toHaveLength(1);
    expect(result.current.diagnostics[0].message).toBe('Reference to undeclared input variable');
    expect(result.current.diagnostics[0].file).toBe('zz_undefined.tf');
    expect(result.current.lastResults.validate?.ok).toBe(false);
    expect(result.current.lastResults.validate?.diagnostics).toHaveLength(1);
  });

  it('clears the diagnostics once the same stage succeeds', async () => {
    let broken = true;
    const harness = buildFetch((url) => {
      if (!url.endsWith('/validate')) return defaultResponder(url);
      return jsonOk(broken ? VALIDATE_BROKEN : VALIDATE_REPAIRED);
    });
    vi.stubGlobal('fetch', harness.responder);
    const { result } = renderTofu();

    await act(async () => {
      await result.current.runStage('format');
    });
    await act(async () => {
      await result.current.runStage('init');
    });
    await act(async () => {
      await result.current.runStage('validate');
    });
    expect(result.current.diagnostics).toHaveLength(1);

    broken = false;
    await act(async () => {
      await result.current.runStage('validate');
    });

    expect(result.current.diagnostics).toEqual([]);
    expect(result.current.lastResults.validate?.ok).toBe(true);
  });

  it('tracks the self-repair budget announced by the websocket', async () => {
    const { result } = renderTofu();
    const socket = SocketStub.instances[SocketStub.instances.length - 1];

    sendFrame(socket, {
      type: 'repair_attempt',
      session_id: 'sess-1',
      data: { n: 2, stage: 'validate' },
    });

    expect(result.current.repair).toEqual({
      stage: 'validate',
      attempt: 2,
      maxAttempts: REPAIR_MAX_ATTEMPTS_PER_STAGE,
    });
    expect(REPAIR_MAX_ATTEMPTS_PER_STAGE).toBe(3); // plan §5 bound
  });

  it('drops the repair chip when the stage finishes', async () => {
    const { result } = renderTofu();
    const socket = SocketStub.instances[SocketStub.instances.length - 1];

    sendFrame(socket, {
      type: 'repair_attempt',
      session_id: 'sess-1',
      data: { n: 1, stage: 'validate' },
    });
    expect(result.current.repair?.stage).toBe('validate');

    sendFrame(socket, {
      type: 'stage_finished',
      session_id: 'sess-1',
      data: { stage: 'validate', ok: true, duration_ms: 12, exit_code: 0 },
    });

    expect(result.current.repair).toBeNull();
  });

  it('folds websocket diagnostics into the observable stage result', async () => {
    const { result } = renderTofu();
    const socket = SocketStub.instances[SocketStub.instances.length - 1];

    sendFrame(socket, {
      type: 'diagnostics',
      session_id: 'sess-1',
      data: {
        stage: 'validate',
        found: 2,
        items: [
          { severity: 'error', message: 'Missing argument', file: 'main.tf', line: 3, column: 1 },
          { severity: 'warning', message: 'Deprecated syntax', file: 'main.tf', line: 9, column: 5 },
        ],
      },
    });

    await waitFor(() => expect(result.current.diagnostics).toHaveLength(2));
    expect(result.current.lastResults.validate?.stage).toBe('validate');
    expect(result.current.lastResults.validate?.diagnostics?.map((d) => d.message)).toEqual([
      'Missing argument',
      'Deprecated syntax',
    ]);
    expect(logs.some((entry) => entry.message.includes('2 diagnostic(s) reported'))).toBe(true);
  });
});
