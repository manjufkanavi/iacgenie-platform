// SPDX-License-Identifier: MPL-2.0
/**
 * T3 — PromptCanvas suggestion dropdown: debounce, hybrid render (local +
 * LLM merged), keyboard navigation, ARIA wiring, and silent degradation.
 *
 * T8 — extended with the Tier-1 instant lane: the `promptSuggestions` module
 * mock now ALSO mocks `fetchInstantSuggestions` (default resolve null → lane
 * inert), keeping every pre-existing raw-fetch call-count assertion valid,
 * plus the 'Tier-1 instant rows' suite (merge order, dedupe, cap, ungated
 * open, keyboard nav, dismissal, debounce/abort).
 *
 * Fake-timer discipline: every async step goes through
 * `vi.advanceTimersByTimeAsync` (flushes microtasks between timer callbacks)
 * plus an `act`-wrapped microtask drain — plain `waitFor` would poll on faked
 * intervals and hang.
 */
import { useState } from 'react';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';
import PromptCanvas from '../pipeline/PromptCanvas';
import {
  invalidatePromptSuggestionsCache,
  matchSuggestions,
  hashSuggestionLabel,
} from '../pipeline/promptSuggestions';

// fetchPromptSuggestions returns null when getAuthHeaders throws — pin auth
// so the fetch path is actually exercised.
vi.mock('../services/authHeaders', () => ({
  getAuthHeaders: vi.fn(() => ({ Authorization: 'Bearer test-token' })),
}));

const { fetchSuggestionsSpy, fetchInstantSpy, sendTelemetrySpy } = vi.hoisted(() => ({
  fetchSuggestionsSpy: vi.fn(),
  fetchInstantSpy: vi.fn(),
  sendTelemetrySpy: vi.fn(async (..._args: unknown[]) => {}),
}));

vi.mock('../pipeline/promptSuggestions', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../pipeline/promptSuggestions')>();
  return {
    ...actual,
    fetchPromptSuggestions: (...args: Parameters<typeof actual.fetchPromptSuggestions>) => {
      fetchSuggestionsSpy(...args);
      return actual.fetchPromptSuggestions(...args);
    },
    // T8 (correction C3): MODULE-MOCK the instant lane — do NOT passthrough to
    // actual (that would hit the stubbed global fetch and inflate the raw
    // fetch call counts pinned by the existing tests). Default behavior is
    // resolve(null) → the lane is inert unless a test opts in.
    fetchInstantSuggestions: (...args: Parameters<typeof actual.fetchInstantSuggestions>) =>
      fetchInstantSpy(...args),
    // T9: MODULE-MOCK the telemetry sender file-wide (same technique as the T8
    // instant lane) — inert by default so the raw-fetch call-count assertions
    // pinned by the pre-existing tests stay valid (no /api/suggestion-telemetry
    // POSTs leak into the stubbed global fetch).
    sendSuggestionTelemetry: sendTelemetrySpy,
    clearShownTelemetryDedupe: vi.fn(),
  };
});

const LISTBOX_ID = 'prompt-suggestions-listbox';

const baseProps = {
  prompt: '',
  setPrompt: vi.fn(),
  model: 'claude-sonnet',
  setModel: vi.fn(),
  provider: 'aws',
  setProvider: vi.fn(),
  onSubmit: vi.fn(),
  isLoading: false,
  modelOptions: [{ value: 'claude-sonnet', label: 'Claude Sonnet' }],
  providerOptions: [{ value: 'aws', label: 'AWS' }],
};

/** Drain the microtask queue inside act() so React commits pending state. */
const flushMicrotasks = async (): Promise<void> => {
  for (let i = 0; i < 25; i += 1) {
    // eslint-disable-next-line no-await-in-loop
    await act(async () => {
      await Promise.resolve();
    });
  }
};

/** Fire the 400ms debounce and let the fetch promise chain settle. */
const settleDebounce = async (): Promise<void> => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(400);
  });
  await flushMicrotasks();
};

/** T8: fire the 100ms Tier-1 instant debounce and let it settle. */
const settleInstantDebounce = async (): Promise<void> => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(100);
  });
  await flushMicrotasks();
};

const instantRow = (label: string, template?: string) => ({
  label,
  template: template ?? `${label} — server template`,
  category: 'network' as const,
});

const getTextarea = (): HTMLTextAreaElement =>
  screen.getByLabelText(/infrastructure prompt/i) as HTMLTextAreaElement;

const typeInto = (textarea: HTMLTextAreaElement, value: string): void => {
  fireEvent.change(textarea, { target: { value } });
};

beforeEach(() => {
  vi.useFakeTimers();
  invalidatePromptSuggestionsCache();
  vi.stubGlobal('fetch', vi.fn());
  fetchSuggestionsSpy.mockClear();
  // T8: inert-by-default instant lane (resolve null) for every test unless a
  // case overrides it.
  fetchInstantSpy.mockReset();
  fetchInstantSpy.mockResolvedValue(null);
  // T9: telemetry sender spy is inert-by-default (resolved promise) for every test.
  sendTelemetrySpy.mockClear();
});

afterEach(() => {
  invalidatePromptSuggestionsCache();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('PromptCanvas suggestion dropdown', () => {
  it('shows no dropdown below 2 trimmed characters', () => {
    render(<PromptCanvas {...baseProps} prompt="e" />);
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();

    render(<PromptCanvas {...baseProps} prompt=" " />);
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
  });

  it('shows instant local matches at >=2 characters', () => {
    render(<PromptCanvas {...baseProps} prompt="eks" />);
    const listbox = screen.getByRole('listbox');
    expect(listbox).toBeInTheDocument();
    expect(listbox).toHaveAttribute('aria-label', 'Prompt suggestions');

    const options = screen.getAllByRole('option');
    expect(options.length).toBeGreaterThan(0);
    expect(options.some((option) => /EKS/i.test(option.textContent ?? ''))).toBe(true);
    // No LLM answer yet — no shimmer before the debounce fires.
    expect(screen.queryByText(/asking the architect/i)).not.toBeInTheDocument();
  });

  it('shows the shimmer row while the LLM fetch is in flight (after 400ms debounce)', async () => {
    // Never-resolving fetch stub — the request stays pending forever.
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementation(
      () => new Promise(() => {})
    );

    render(<PromptCanvas {...baseProps} prompt="eks" />);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });
    await flushMicrotasks();

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/asking the architect/i)).toBeInTheDocument();
    // Local rows remain visible alongside the shimmer.
    expect(screen.getAllByRole('option').length).toBeGreaterThan(0);
  });

  it('merges LLM rows on top of local rows when the fetch resolves cleanly', async () => {
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: true,
      json: async () => ({
        suggestions: [
          {
            label: 'LLM EKS Idea',
            template: 'Deploy EKS with custom addon',
            category: 'compute',
          },
        ],
        degraded: null,
      }),
    });

    render(<PromptCanvas {...baseProps} prompt="eks" />);
    await settleDebounce();

    const options = screen.getAllByRole('option');
    expect(options[0]).toHaveTextContent(/LLM EKS Idea/);
    // Local rows still fill the list behind the LLM row.
    expect(options.some((option) => /EKS cluster with Redis/i.test(option.textContent ?? ''))).toBe(true);
    // Shimmer is gone once the fetch settled.
    expect(screen.queryByText(/asking the architect/i)).not.toBeInTheDocument();
  });

  it('silently falls back to local-only rows on fetch rejection (no error UI)', async () => {
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error('Network error')
    );

    render(<PromptCanvas {...baseProps} prompt="eks" />);
    await settleDebounce();

    const options = screen.getAllByRole('option');
    expect(options.length).toBeGreaterThan(0);
    expect(options[0]).toHaveTextContent(/EKS/i);
    expect(screen.queryByText(/error/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/asking the architect/i)).not.toBeInTheDocument();
  });

  it('ArrowDown highlights (aria-selected) and Enter accepts without submitting', async () => {
    const setPrompt = vi.fn();
    const onSubmit = vi.fn();
    render(<PromptCanvas {...baseProps} setPrompt={setPrompt} onSubmit={onSubmit} prompt="eks" />);

    const textarea = getTextarea();
    fireEvent.keyDown(textarea, { key: 'ArrowDown' });

    const options = screen.getAllByRole('option');
    expect(options[0]).toHaveAttribute('aria-selected', 'true');

    fireEvent.keyDown(textarea, { key: 'Enter' });
    // The accepted value must be a catalog template (a non-empty string).
    expect(setPrompt).toHaveBeenCalledTimes(1);
    const accepted = setPrompt.mock.calls[0][0] as string;
    expect(typeof accepted).toBe('string');
    expect(accepted.length).toBeGreaterThan(0);
    // Accepting fills the prompt — it must NOT submit.
    expect(onSubmit).not.toHaveBeenCalled();
    // Dropdown closed after accepting.
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
  });

  it('accepts via click too (fills prompt, closes dropdown)', () => {
    const setPrompt = vi.fn();
    render(<PromptCanvas {...baseProps} setPrompt={setPrompt} prompt="eks" />);

    const options = screen.getAllByRole('option');
    fireEvent.click(options[0]);
    expect(setPrompt).toHaveBeenCalledTimes(1);
    expect(typeof (setPrompt.mock.calls[0][0] as string)).toBe('string');
    // Dropdown closed after accepting the highlighted template query.
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
  });

  it('closes on Escape and retyping the same query keeps it closed', () => {
    // Controlled harness — typing must actually move the `prompt` prop.
    const Harness = ({ initial }: { initial: string }) => {
      const [value, setValue] = useState(initial);
      return <PromptCanvas {...baseProps} prompt={value} setPrompt={setValue} />;
    };
    render(<Harness initial="eks" />);
    const textarea = getTextarea();

    expect(screen.getByRole('listbox')).toBeInTheDocument();

    fireEvent.keyDown(textarea, { key: 'Escape' });
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();

    // Retype the SAME query — suppression must hold.
    typeInto(textarea, '');
    typeInto(textarea, 'e');
    typeInto(textarea, 'ek');
    typeInto(textarea, 'eks');
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();

    // A DIFFERENT query reopens normally.
    typeInto(textarea, 'vpc');
    expect(screen.getByRole('listbox')).toBeInTheDocument();
  });

  it('Tab closes the dropdown without accepting', () => {
    const setPrompt = vi.fn();
    render(<PromptCanvas {...baseProps} setPrompt={setPrompt} prompt="eks" />);
    expect(screen.getByRole('listbox')).toBeInTheDocument();

    fireEvent.keyDown(getTextarea(), { key: 'Tab' });
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    expect(setPrompt).not.toHaveBeenCalled();
  });

  it('wires aria-autocomplete, aria-controls and aria-activedescendant', () => {
    render(<PromptCanvas {...baseProps} prompt="eks" />);
    const textarea = getTextarea();

    expect(textarea).toHaveAttribute('aria-autocomplete', 'list');
    expect(textarea).toHaveAttribute('aria-label', 'Infrastructure prompt');
    expect(textarea).toHaveAttribute('aria-controls', LISTBOX_ID);
    expect(textarea).not.toHaveAttribute('aria-activedescendant');

    fireEvent.keyDown(textarea, { key: 'ArrowDown' });
    expect(textarea).toHaveAttribute('aria-activedescendant', `${LISTBOX_ID}-option-0`);
    fireEvent.keyDown(textarea, { key: 'ArrowDown' });
    expect(textarea).toHaveAttribute('aria-activedescendant', `${LISTBOX_ID}-option-1`);
  });

  it('omits aria-controls while the dropdown is closed', () => {
    render(<PromptCanvas {...baseProps} prompt="e" />);
    const textarea = getTextarea();
    expect(textarea).toHaveAttribute('aria-autocomplete', 'list');
    expect(textarea).not.toHaveAttribute('aria-controls');
  });

  it('keeps Enter-to-submit when no suggestion is highlighted or dropdown closed', () => {
    const onSubmit = vi.fn();
    // Dropdown closed (no local matches for this query).
    const first = render(<PromptCanvas {...baseProps} onSubmit={onSubmit} prompt="zzzqqq" />);
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    fireEvent.keyDown(getTextarea(), { key: 'Enter' });
    expect(onSubmit).toHaveBeenCalledTimes(1);
    first.unmount();

    // Dropdown open but nothing highlighted -> still submits.
    render(<PromptCanvas {...baseProps} onSubmit={onSubmit} prompt="eks" />);
    fireEvent.keyDown(getTextarea(), { key: 'Enter' });
    expect(onSubmit).toHaveBeenCalledTimes(2);
  });

  it('keeps the submit button pins intact', () => {
    render(<PromptCanvas {...baseProps} prompt="eks" />);
    const submit = screen.getByTestId('generator-submit-button');
    expect(submit).toHaveAttribute('aria-label', 'Generate');
    const className = submit.className;
    expect(className).toContain('min-h-[44px]');
    expect(className).toContain('min-w-[44px]');
    expect(className).toContain('sm:min-h-0');
    expect(className).toContain('sm:min-w-0');
  });

  it('shows exactly 3 featured starter chips when the prompt is empty', () => {
    const setPrompt = vi.fn();
    render(<PromptCanvas {...baseProps} setPrompt={setPrompt} prompt="" />);

    const chipLabels = [
      'VPC with public/private subnets',
      'VPC + NAT gateways',
      'ALB with target group',
    ];
    for (const label of chipLabels) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }

    fireEvent.click(screen.getByText('VPC with public/private subnets'));
    expect(setPrompt).toHaveBeenCalledWith('VPC with public/private subnets');
  });

  it('renders provider-specific starter chips', () => {
    const first = render(<PromptCanvas {...baseProps} provider="gcp" prompt="" />);

    expect(screen.getByText('Compute Engine instance')).toBeInTheDocument();
    expect(screen.getByText('GKE cluster')).toBeInTheDocument();
    expect(screen.getByText('Cloud Run service')).toBeInTheDocument();
    expect(screen.queryByText('VPC with public/private subnets')).not.toBeInTheDocument();
    first.unmount();

    const second = render(<PromptCanvas {...baseProps} provider="azure" prompt="" />);

    expect(screen.getByText('Virtual Machines')).toBeInTheDocument();
    expect(screen.getByText('AKS cluster')).toBeInTheDocument();
    expect(screen.getByText('App Service plan')).toBeInTheDocument();
    expect(screen.queryByText('Compute Engine instance')).not.toBeInTheDocument();
    second.unmount();
  });

  it('filters the local dropdown by selected provider', () => {
    // gcp selection: 'ec2' has zero local matches -> no listbox at all.
    const first = render(<PromptCanvas {...baseProps} provider="gcp" prompt="ec2" />);
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    first.unmount();

    // Same provider, GCP-relevant query -> instant local matches include GCE.
    render(<PromptCanvas {...baseProps} provider="gcp" prompt="compute engine" />);
    const listbox = screen.getByRole('listbox');
    expect(listbox).toBeInTheDocument();
    const options = screen.getAllByRole('option');
    expect(
      options.some((option) => (option.textContent ?? '').includes('Compute Engine instance'))
    ).toBe(true);
  });

  it('forwards projectId/modelConfigId into the fetch body as project_id/model_config_id', async () => {
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: true,
      json: async () => ({ suggestions: [], degraded: null }),
    });

    render(
      <PromptCanvas
        {...baseProps}
        prompt="eks"
        projectId="proj-123"
        modelConfigId="cfg-456"
      />
    );
    await settleDebounce();

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    const [, init] = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    const body = JSON.parse(init.body);
    expect(body.project_id).toBe('proj-123');
    expect(body.model_config_id).toBe('cfg-456');
    expect(init.headers).toMatchObject({ Authorization: 'Bearer test-token' });
  });

  it('works fully without projectId/modelConfigId (undefined in body)', async () => {
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: true,
      json: async () => ({ suggestions: [], degraded: null }),
    });

    render(<PromptCanvas {...baseProps} prompt="eks" />);
    await settleDebounce();

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    const [, init] = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    const body = JSON.parse(init.body);
    expect(body.project_id).toBeUndefined();
    expect(body.model_config_id).toBeUndefined();
  });

  it('fires the LLM fetch for a query with NO local catalog hits (ungated)', async () => {
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: true,
      json: async () => ({
        suggestions: [
          { label: 'Quantum Mesh', template: 'Stand up a quantum mesh network', category: 'network' },
        ],
        degraded: null,
      }),
    });

    render(<PromptCanvas {...baseProps} prompt="zzzqqq" />);
    await settleDebounce();

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    const [, init] = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(JSON.parse(init.body).prompt).toBe('zzzqqq');
    expect(fetchSuggestionsSpy).toHaveBeenCalledWith(
      'zzzqqq',
      expect.objectContaining({ signal: expect.any(AbortSignal) })
    );
    // The LLM row alone opens the dropdown.
    expect(screen.getByRole('listbox')).toBeInTheDocument();
    expect(screen.getByText('Quantum Mesh')).toBeInTheDocument();
  });

  it('carries provider/cm_tool preferences into the fetch and wire body; cmTool defaults to none', async () => {
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: true,
      json: async () => ({ suggestions: [], degraded: null }),
    });

    const first = render(<PromptCanvas {...baseProps} provider="gcp" cmTool="ansible" prompt="eks" />);
    await settleDebounce();
    expect(fetchSuggestionsSpy).toHaveBeenCalledWith(
      'eks',
      expect.objectContaining({ provider: 'gcp', cmTool: 'ansible' })
    );
    let body = JSON.parse((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0][1].body);
    expect(body.provider).toBe('gcp');
    expect(body.cm_tool).toBe('ansible');
    expect(body.output_type).toBeUndefined();
    first.unmount();

    const second = render(<PromptCanvas {...baseProps} prompt="eks" />);
    await settleDebounce();
    expect(fetchSuggestionsSpy).toHaveBeenLastCalledWith(
      'eks',
      expect.objectContaining({ provider: 'aws', cmTool: 'none' })
    );
    const calls = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls;
    body = JSON.parse(calls[calls.length - 1][1].body);
    expect(body.cm_tool).toBe('none');
  });

  it('re-anchors typing into a visible suggestion without refetching', async () => {
    const Harness = ({ initial }: { initial: string }) => {
      const [value, setValue] = useState(initial);
      return <PromptCanvas {...baseProps} prompt={value} setPrompt={setValue} />;
    };
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: true,
      json: async () => ({
        suggestions: [
          {
            label: 'Deploy API Gateway',
            template: 'Deploy an API gateway with request throttling',
            category: 'compute',
          },
        ],
        degraded: null,
      }),
    });

    render(<Harness initial="" />);
    const textarea = getTextarea();

    typeInto(textarea, 'dep'); // no local hits — ungated LLM lane
    await settleDebounce();
    expect(screen.getByText('Deploy API Gateway')).toBeInTheDocument();

    typeInto(textarea, 'deplo'); // still a prefix of the template — re-anchor
    await flushMicrotasks();
    expect(screen.getByText('Deploy API Gateway')).toBeInTheDocument(); // remainder stays visible
    await act(async () => {
      await vi.advanceTimersByTimeAsync(800); // well past the 400ms debounce
    });
    expect(fetchSuggestionsSpy).toHaveBeenCalledTimes(1); // no refetch while anchored
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Deploy API Gateway')).toBeInTheDocument();

    typeInto(textarea, 'deployx'); // prefix broken — normal flow resumes
    await settleDebounce();
    expect(fetchSuggestionsSpy).toHaveBeenCalledTimes(2);
    expect(fetchSuggestionsSpy).toHaveBeenLastCalledWith(
      'deployx',
      expect.objectContaining({ signal: expect.any(AbortSignal) })
    );
  });
});

describe('PromptCanvas dropdown — Tier-1 instant rows', () => {
  it('renders instant rows UNDER the local rows (total capped at 5)', async () => {
    fetchInstantSpy.mockResolvedValue({
      suggestions: [instantRow('Server Tier One')],
      degraded: null,
    });

    // NOTE: prompt='eks' already fills all 5 local slots under any provider
    // pool with headroom-free matches, so this scenario uses 'cron' (exactly
    // 3 local hits unfiltered) — same contract: locals first, server row last.
    render(<PromptCanvas {...baseProps} provider="" prompt="cron" />);
    const before = screen.getAllByRole('option').map((option) => option.textContent ?? '');
    expect(before.some((text) => text.includes('cron baseline'))).toBe(true);
    expect(before.every((text) => !text.includes('Server Tier One'))).toBe(true);

    await settleInstantDebounce();

    const options = screen.getAllByRole('option');
    expect(options.length).toBeLessThanOrEqual(5);
    const texts = options.map((option) => option.textContent ?? '');
    // Local rows first ...
    expect(texts[0]).toContain('cron baseline');
    // ... the server row lands after them.
    expect(texts[texts.length - 1]).toContain('Server Tier One');
  });

  it('dedupes an instant row whose normalized label equals a local row (local wins)', async () => {
    fetchInstantSpy.mockResolvedValue({
      suggestions: [
        instantRow('EKS CLUSTER WITH REDIS!', 'SERVER VARIANT TEMPLATE — must not render'),
      ],
      degraded: null,
    });

    render(<PromptCanvas {...baseProps} prompt="eks" />);
    await settleInstantDebounce();

    const matches = screen.getAllByRole('option').filter((option) =>
      /EKS cluster with Redis/i.test(option.textContent ?? '')
    );
    expect(matches).toHaveLength(1);
    // First-wins: the LOCAL variant (with its catalog template) is kept.
    expect(matches[0]?.textContent).toContain('OpenLiteSpeed');
    expect(screen.queryByText(/SERVER VARIANT TEMPLATE/)).not.toBeInTheDocument();
  });

  it('caps the merged list at 5 — trailing instant rows drop silently', async () => {
    fetchInstantSpy.mockResolvedValue({
      suggestions: [
        instantRow('Instant A'),
        instantRow('Instant B'),
        instantRow('Instant C'),
        instantRow('Instant D'),
      ],
      degraded: null,
    });

    // 'cron' over the UNFILTERED pool has exactly 3 local hits.
    render(<PromptCanvas {...baseProps} provider="" prompt="cron" />);
    expect(screen.getAllByRole('option')).toHaveLength(3);

    await settleInstantDebounce();

    const options = screen.getAllByRole('option');
    expect(options).toHaveLength(5);
    const texts = options.map((option) => option.textContent ?? '');
    // Local rows keep their slots; only the first two instant rows fit.
    expect(texts[0]).toContain('cron baseline');
    expect(texts[3]).toContain('Instant A');
    expect(texts[4]).toContain('Instant B');
  });

  it('keeps LLM enrichment on top of [local…, instant…] when it lands', async () => {
    fetchInstantSpy.mockResolvedValue({
      suggestions: [instantRow('Server Tier One')],
      degraded: null,
    });
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: true,
      json: async () => ({
        suggestions: [
          { label: 'LLM Cron Idea', template: 'Deploy a smarter cron fleet', category: 'compute' },
        ],
        degraded: null,
      }),
    });

    render(<PromptCanvas {...baseProps} provider="" prompt="cron" />);
    await settleInstantDebounce();
    await settleDebounce();

    const texts = screen.getAllByRole('option').map((option) => option.textContent ?? '');
    expect(texts[0]).toContain('LLM Cron Idea');
    expect(texts.slice(1, 4).some((text) => text.includes('cron'))).toBe(true);
    expect(texts[texts.length - 1]).toContain('Server Tier One');
  });

  it('fails silently when the instant fetch rejects (no error UI, locals intact)', async () => {
    fetchInstantSpy.mockRejectedValue(new Error('instant boom'));

    render(<PromptCanvas {...baseProps} prompt="eks" />);
    const beforeCount = screen.getAllByRole('option').length;

    await settleInstantDebounce();

    expect(screen.getAllByRole('option')).toHaveLength(beforeCount);
    expect(screen.getByRole('listbox')).toBeInTheDocument();
    expect(screen.queryByText(/error/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/asking the architect/i)).not.toBeInTheDocument();
  });

  it('debounces the instant lane 100ms and cancels a pending fire on retype', async () => {
    const Harness = ({ initial }: { initial: string }) => {
      const [value, setValue] = useState(initial);
      return <PromptCanvas {...baseProps} prompt={value} setPrompt={setValue} />;
    };
    fetchInstantSpy.mockResolvedValue({ suggestions: [instantRow('Server Tier One')], degraded: null });

    render(<Harness initial="" />);
    const textarea = getTextarea();

    typeInto(textarea, 'e');
    typeInto(textarea, 'ex'); // schedules the instant debounce
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50); // still inside the 100ms window
    });
    expect(fetchInstantSpy).not.toHaveBeenCalled();

    typeInto(textarea, 'eks'); // rapid retype — prior scheduled call must die
    await settleInstantDebounce();

    expect(fetchInstantSpy).toHaveBeenCalledTimes(1);
    expect(fetchInstantSpy).toHaveBeenCalledWith(
      'eks',
      expect.objectContaining({ signal: expect.any(AbortSignal) })
    );
    // The LLM lane was rescheduled too — not fired within this window.
    expect(fetchSuggestionsSpy).not.toHaveBeenCalled();
  });

  it('opens the listbox for a query with NO local hits once the server row lands (before the LLM debounce)', async () => {
    fetchInstantSpy.mockResolvedValue({
      suggestions: [instantRow('Quantum Mesh Server Row')],
      degraded: null,
    });

    render(<PromptCanvas {...baseProps} prompt="zzzqqq" />);
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();

    await settleInstantDebounce();

    expect(screen.getByRole('listbox')).toBeInTheDocument();
    expect(screen.getByText('Quantum Mesh Server Row')).toBeInTheDocument();
    // The 400ms LLM lane has NOT fired yet.
    expect(fetchSuggestionsSpy).not.toHaveBeenCalled();
  });

  it('walks keyboard navigation into the instant row and accepts it via Enter', async () => {
    const setPrompt = vi.fn();
    const onSubmit = vi.fn();
    fetchInstantSpy.mockResolvedValue({
      suggestions: [instantRow('Server Tier One', 'Deploy the server tier one instance')],
      degraded: null,
    });

    render(
      <PromptCanvas {...baseProps} provider="" setPrompt={setPrompt} onSubmit={onSubmit} prompt="cron" />
    );
    await settleInstantDebounce();

    const options = screen.getAllByRole('option');
    const lastIndex = options.length - 1;
    const textarea = getTextarea();
    for (let i = 0; i <= lastIndex; i += 1) {
      fireEvent.keyDown(textarea, { key: 'ArrowDown' });
    }
    expect(options[lastIndex]).toHaveAttribute('aria-selected', 'true');

    fireEvent.keyDown(textarea, { key: 'Enter' });
    expect(setPrompt).toHaveBeenCalledTimes(1);
    expect(setPrompt).toHaveBeenCalledWith('Deploy the server tier one instance');
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('Escape dismisses all tiers — retyping the same query stays dismissed', async () => {
    const Harness = ({ initial }: { initial: string }) => {
      const [value, setValue] = useState(initial);
      return <PromptCanvas {...baseProps} prompt={value} setPrompt={setValue} />;
    };
    fetchInstantSpy.mockResolvedValue({
      suggestions: [instantRow('Server Tier One')],
      degraded: null,
    });

    render(<Harness initial="cron" />);
    const textarea = getTextarea();

    await settleInstantDebounce();
    expect(screen.getByRole('listbox')).toBeInTheDocument();
    expect(screen.getByText('Server Tier One')).toBeInTheDocument();

    fireEvent.keyDown(textarea, { key: 'Escape' });
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();

    // Retype the SAME query — dismissal covers the merged list.
    typeInto(textarea, '');
    typeInto(textarea, 'cron');
    await settleInstantDebounce();
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
  });

  it('does not flicker the first option across the instant merge commit', async () => {
    fetchInstantSpy.mockResolvedValue({
      suggestions: [instantRow('Server Tier One')],
      degraded: null,
    });

    render(<PromptCanvas {...baseProps} prompt="eks" />);
    const firstBefore = screen.getAllByRole('option')[0]?.textContent ?? '';
    expect(firstBefore).toContain('EKS cluster with Redis');

    await settleInstantDebounce();

    const firstAfter = screen.getAllByRole('option')[0]?.textContent ?? '';
    expect(firstAfter).toBe(firstBefore);
  });
});


describe('T9 \u2014 suggestion impression telemetry', () => {
  const shownCalls = (): Record<string, unknown>[] =>
    sendTelemetrySpy.mock.calls.map(([payload]) => payload as Record<string, unknown>);

  it('fires shown once per row when the dropdown opens', () => {
    render(<PromptCanvas {...baseProps} prompt="eks" />);
    expect(screen.getByRole('listbox')).toBeInTheDocument();

    const rows = matchSuggestions('eks', 5, 'aws');
    expect(rows.length).toBeGreaterThan(1);
    expect(shownCalls()).toEqual(
      rows.map((row) => ({
        event: 'shown',
        tier: 'local',
        category: row.category,
        provider: 'aws',
        cm_tool: 'none',
        label_hash: hashSuggestionLabel(row.label),
      }))
    );
  });

  it('shown does not re-fire for the same rows while open', () => {
    const { rerender } = render(<PromptCanvas {...baseProps} prompt="eks" />);
    const callsAfterOpen = shownCalls().length;
    expect(callsAfterOpen).toBeGreaterThan(0);

    // Re-render that keeps the rows (prop change only) \u2014 the shown effect's
    // dependencies are untouched, so no additional impressions fire.
    rerender(
      <PromptCanvas
        {...baseProps}
        prompt="eks"
        modelOptions={[{ value: 'claude-sonnet', label: 'Claude Sonnet v2' }]}
      />
    );
    expect(shownCalls().length).toBe(callsAfterOpen);
  });

  it('fires accepted on click', () => {
    render(<PromptCanvas {...baseProps} prompt="eks" />);
    const rows = matchSuggestions('eks', 5, 'aws');

    fireEvent.click(screen.getAllByRole('option')[0]);

    expect(sendTelemetrySpy).toHaveBeenCalledWith({
      event: 'accepted',
      tier: 'local',
      category: rows[0].category,
      provider: 'aws',
      cm_tool: 'none',
      label_hash: hashSuggestionLabel(rows[0].label),
    });
  });

  it('fires accepted on Enter with highlight', () => {
    render(<PromptCanvas {...baseProps} prompt="eks" />);
    const textarea = getTextarea();
    const rows = matchSuggestions('eks', 5, 'aws');

    fireEvent.keyDown(textarea, { key: 'ArrowDown' });
    fireEvent.keyDown(textarea, { key: 'Enter' });

    expect(sendTelemetrySpy).toHaveBeenCalledWith(
      expect.objectContaining({
        event: 'accepted',
        tier: 'local',
        category: rows[0].category,
        provider: 'aws',
        cm_tool: 'none',
        label_hash: hashSuggestionLabel(rows[0].label),
      })
    );
  });

  it('fires dismissed on Escape with the highlighted-or-first row context', () => {
    render(<PromptCanvas {...baseProps} prompt="eks" />);
    const textarea = getTextarea();
    const rows = matchSuggestions('eks', 5, 'aws');

    fireEvent.keyDown(textarea, { key: 'Escape' });

    expect(sendTelemetrySpy).toHaveBeenCalledWith({
      event: 'dismissed',
      tier: 'local',
      category: rows[0].category,
      provider: 'aws',
      cm_tool: 'none',
      label_hash: hashSuggestionLabel(rows[0].label),
    });
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
  });
});
