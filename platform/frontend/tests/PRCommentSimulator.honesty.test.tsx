// SPDX-License-Identifier: MPL-2.0
/**
 * ST-9 — PR Comment Simulator honesty cover.
 *
 * The dispatch handler must (1) read the real fetch response, (2) never toast
 * success on a non-2xx — especially 404 WEBHOOK_NOT_FOUND (no webhook
 * registration matches the synthesized id), (3) render fake plan output only in
 * clearly-marked emulated mode (fetch threw), and (4) ship a neutral simulator
 * identity in the payload.
 *
 * NOTE (deviation from the plan sketch): the component loads
 * `services/authHeaders` via dynamic `import()` on dispatch, which resolves on
 * a later macrotask than a single `act()` flush allows. Waits therefore use
 * `findBy*` / `waitFor` (polling across ticks) instead of one-shot assertions.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import PRCommentSimulator from '../settings/PRCommentSimulator';

const toastMock = vi.hoisted(() =>
  Object.assign(vi.fn(), {
    success: vi.fn(),
    error: vi.fn(),
    loading: vi.fn(),
    dismiss: vi.fn(),
    custom: vi.fn(() => ''),
    remove: vi.fn(),
  })
);
// The component imports `{ toast }` as a NAMED import; provide both named and
// default so the spy works either way.
vi.mock('react-hot-toast', () => ({ __esModule: true, default: toastMock, toast: toastMock }));

const TOKEN = 'test.jwt.token';

const jsonResponse = (body: unknown, init: { ok?: boolean; status?: number } = {}) => {
  const ok = init.ok ?? true;
  const status = init.status ?? (ok ? 200 : 500);
  return {
    ok,
    status,
    headers: { get: (name: string) => (name.toLowerCase() === 'content-type' ? 'application/json' : null) },
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
};

const dispatchButton = () => screen.getByRole('button', { name: /dispatch webhook event/i });

const renderSimulator = () =>
  render(
    <PRCommentSimulator projectId="proj-1" repoId="repo-1" repoName="iacgenie" provider="github" branch="main" />
  );

const clickDispatch = () => {
  fireEvent.click(dispatchButton());
};

describe('PRCommentSimulator — honest dispatch outcomes (ST-9)', () => {
  beforeEach(() => {
    localStorage.setItem('iacgenie_token', TOKEN);
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('reports a 404 webhook-not-found honestly: error toast, inline message, no success toast, no fake plan output', async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({ detail: { message: 'Webhook not found', code: 'WEBHOOK_NOT_FOUND' } }, { ok: false, status: 404 })
    );
    vi.stubGlobal('fetch', fetchMock);

    renderSimulator();
    clickDispatch();

    await screen.findByTestId('dispatch-result');
    await vi.waitFor(() => expect(toastMock.error).toHaveBeenCalled());

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(toastMock.error).toHaveBeenCalledWith(
      'No matching webhook registration — register one in the webhook setup first.'
    );
    expect(toastMock.success).not.toHaveBeenCalled();
    const panel = screen.getByTestId('dispatch-result');
    expect(panel.textContent).toContain('Dispatch rejected (HTTP 404)');
    expect(panel.textContent).toContain('No matching webhook registration');
    expect(screen.queryByRole('article')).toBeNull();
    expect(screen.queryByTestId('simulated-output-banner')).toBeNull();
  });

  it('surfaces the real 2xx outcome: success toast names endpoint acceptance, no fake plan output', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => jsonResponse({ message: 'Webhook processed successfully', data: {} }))
    );

    renderSimulator();
    clickDispatch();

    await screen.findByTestId('dispatch-result');
    await vi.waitFor(() => expect(toastMock.success).toHaveBeenCalled());

    expect(toastMock.success).toHaveBeenCalledWith(
      'Test payload accepted by webhook endpoint (HTTP 200). No real PR comment was posted.'
    );
    const panel = screen.getByTestId('dispatch-result');
    expect(panel.textContent).toContain('Webhook accepted (HTTP 200)');
    expect(panel.textContent).toContain('Webhook processed successfully');
    expect(screen.queryByRole('article')).toBeNull();
  });

  it('falls back to clearly-marked emulated output when the backend is unreachable', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => {
      throw new TypeError('Failed to fetch');
    }));

    renderSimulator();
    clickDispatch();

    await screen.findByTestId('simulated-output-banner');

    expect(screen.getByTestId('simulated-output-banner').textContent).toContain('SIMULATED OUTPUT');
    expect(screen.getByRole('article')).toBeInTheDocument();
    expect(screen.queryByText('No Webhook Dispatched Yet')).toBeNull();
    expect(toastMock.success).not.toHaveBeenCalled();
    expect(toastMock).toHaveBeenCalled();
  });

  it('ships a neutral simulator identity in the payload (no hardcoded personal login)', async () => {
    let capturedBody = '';
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      capturedBody = String(init?.body ?? '');
      return jsonResponse({ message: 'ok' });
    });
    vi.stubGlobal('fetch', fetchMock);

    renderSimulator();
    clickDispatch();

    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await screen.findByTestId('dispatch-result');

    expect(fetchMock).toHaveBeenCalledWith('/api/webhooks/receive/proj-1-iacgenie', expect.objectContaining({ method: 'POST' }));
    const payload = JSON.parse(capturedBody);
    expect(payload.sender.login).toBe('digger-simulator');
    expect(capturedBody).not.toContain('manjufkanavi');
  });
});
