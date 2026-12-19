// SPDX-License-Identifier: MPL-2.0
/**
 * T3 — PromptCanvas suggestion dropdown: debounce, hybrid render (local +
 * LLM merged), keyboard navigation, ARIA wiring, and silent degradation.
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
import { invalidatePromptSuggestionsCache } from '../pipeline/promptSuggestions';

// fetchPromptSuggestions returns null when getAuthHeaders throws — pin auth
// so the fetch path is actually exercised.
vi.mock('../services/authHeaders', () => ({
  getAuthHeaders: vi.fn(() => ({ Authorization: 'Bearer test-token' })),
}));

const { fetchSuggestionsSpy } = vi.hoisted(() => ({ fetchSuggestionsSpy: vi.fn() }));

vi.mock('../pipeline/promptSuggestions', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../pipeline/promptSuggestions')>();
  return {
    ...actual,
    fetchPromptSuggestions: (...args: Parameters<typeof actual.fetchPromptSuggestions>) => {
      fetchSuggestionsSpy(...args);
      return actual.fetchPromptSuggestions(...args);
    },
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
