// SPDX-License-Identifier: MPL-2.0
/**
 * Card P2.2 \u2014 ConfigPreviewPanel honesty contract.
 *   * success ok:true \u2192 watermark badge, exit code + output tail visible;
 *   * ok:false / timed_out \u2192 failure styling, never dressed up as success;
 *   * honest no_playbook/sim_disabled/error \u2192 informational blocks quoting the
 *     server detail, NO success wording, no crash;
 *   * null \u2192 "not generated yet" + regenerate callback fires.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import ConfigPreviewPanel from '../pipeline/ConfigPreviewPanel';
import type { ConfigPreviewDoc } from '../services/tofuPlanService';

const SUCCESS: ConfigPreviewDoc = {
  session_id: 'sid-1',
  tool: 'ansible',
  mode: 'verify',
  argv: ['ansible-playbook', '--syntax-check', 'site.yml'],
  exit_code: 0,
  timed_out: false,
  ok: true,
  output_tail: 'playbook OK \u2014 no errors found',
  targets: ['cfg-1', 'cfg-2'],
  profile: 'sim-native',
  node_topology: 'container-native',
  fidelity: 'SIMULATED',
  inputs_digest: 'digest-1',
  generated_at: '2026-12-08T16:04:11Z',
  sha256: 'ff' + '0'.repeat(62),
};

const HONEST = (status: 'no_playbook' | 'sim_disabled' | 'error', detail: string) => ({
  status,
  detail,
  sha256: 'ab' + '1'.repeat(62),
});

describe('ConfigPreviewPanel (P2.2)', () => {
  it('renders a passing dry-run with watermark, exit code and output tail', () => {
    render(<ConfigPreviewPanel preview={SUCCESS} />);

    expect(screen.getByTestId('config-preview-panel')).toBeInTheDocument();
    // The shared SIMULATED token, relabelled for the container-native reality.
    expect(screen.getByTestId('sim-watermark-badge').textContent).toContain('container dry-run');
    const pass = screen.getByTestId('config-preview-pass');
    expect(pass.textContent).toContain('exit 0');
    // Passed runs collapse the tail (<details> closed by default) but keep it in DOM.
    expect(screen.getByTestId('config-preview-output-tail').textContent).toBe(SUCCESS.output_tail);
    // Meta row facts.
    expect(screen.getByText('targets: 2')).toBeInTheDocument();
    expect(screen.queryByTestId('config-preview-fail')).not.toBeInTheDocument();
  });

  it('shows failure styling for a failed dry-run (never success wording)', () => {
    render(
      <ConfigPreviewPanel preview={{ ...SUCCESS, ok: false, exit_code: 2, output_tail: 'ERROR! syntax error' }} />
    );

    const fail = screen.getByTestId('config-preview-fail');
    expect(fail.textContent).toContain('exit 2');
    expect(screen.queryByTestId('config-preview-pass')).not.toBeInTheDocument();
    expect(screen.queryByText(/passed/i)).not.toBeInTheDocument();
    // Failed tails are shown verbatim (details opened).
    const tail = screen.getByTestId('config-preview-output-tail');
    expect(tail.textContent).toBe('ERROR! syntax error');
    expect(tail.closest('details')?.hasAttribute('open')).toBe(true);
  });

  it('renders no_playbook as an honest informational block with server detail', () => {
    render(<ConfigPreviewPanel preview={HONEST('no_playbook', "no generated ansible playbook found under 'webcfg'")} />);

    const block = screen.getByTestId('config-preview-honest-no_playbook');
    expect(block.textContent).toContain('No generated playbook found');
    expect(screen.getByTestId('config-preview-detail').textContent).toContain("no generated ansible playbook");
    expect(screen.queryByTestId('config-preview-pass')).not.toBeInTheDocument();
    expect(block.textContent).toContain(
      'The dry-run preview could not run. Approving signs the infrastructure plan and records this status for audit.'
    );
  });

  it('renders sim_disabled honestly with the server sentence', () => {
    render(<ConfigPreviewPanel preview={HONEST('sim_disabled', "cm sandbox disabled for project 'p1'")} />);

    const block = screen.getByTestId('config-preview-honest-sim_disabled');
    expect(block.textContent).toContain('CM sandbox disabled');
    expect(screen.getByTestId('config-preview-detail').textContent).toContain("cm sandbox disabled");
    expect(screen.queryByText(/passed/i)).not.toBeInTheDocument();
  });

  it('renders error status as a failed preview with the verbatim detail', () => {
    render(<ConfigPreviewPanel preview={HONEST('error', 'TimeoutError: sandbox spawn exceeded budget')} />);

    const block = screen.getByTestId('config-preview-honest-error');
    expect(block.textContent).toContain('Preview failed');
    expect(screen.getByTestId('config-preview-detail').textContent).toContain('TimeoutError');
    expect(screen.queryByTestId('config-preview-pass')).not.toBeInTheDocument();
  });

  it('null preview shows "not generated yet" and fires the regenerate callback', () => {
    const onRegenerate = vi.fn();
    render(<ConfigPreviewPanel preview={null} onRegenerate={onRegenerate} />);

    expect(screen.getByTestId('config-preview-missing').textContent).toContain('Preview not generated yet.');
    fireEvent.click(screen.getByTestId('config-preview-regenerate'));
    expect(onRegenerate).toHaveBeenCalledTimes(1);
  });

  it('offers Re-run for honest statuses when a regenerate callback exists', () => {
    const onRegenerate = vi.fn();
    render(<ConfigPreviewPanel preview={HONEST('no_playbook', 'none')} onRegenerate={onRegenerate} />);

    fireEvent.click(screen.getByTestId('config-preview-regenerate'));
    expect(onRegenerate).toHaveBeenCalledTimes(1);
  });
  // --- F4 (t_c0cca2d2): chef sandbox-preview copy + doc note -----------------

  const CHEF_NOTE =
    'Chef has no native noop: this preview re-runs the converge command inside a sandbox node container as an idempotency proof \u2014 it is not a simulated apply and says nothing about remote state.';

  const CHEF_SUCCESS: ConfigPreviewDoc = {
    ...SUCCESS,
    tool: 'chef',
    argv: ['chef-apply', 'recipe.rb'],
    note: CHEF_NOTE,
  };

  it('chef success doc renders the note verbatim and NEVER the dry-run wording', () => {
    render(<ConfigPreviewPanel preview={CHEF_SUCCESS} />);

    // Note rendered VERBATIM under its testid.
    expect(screen.getByTestId('config-preview-note').textContent).toBe(CHEF_NOTE);
    // Chef heading + status labels.
    expect(screen.getByText('Configuration management sandbox preview')).toBeInTheDocument();
    expect(screen.getByTestId('config-preview-pass').textContent).toContain('Sandbox check');
    // Watermark relabelled away from the dry-run token.
    const badge = screen.getByTestId('sim-watermark-badge');
    expect(badge.textContent).not.toBe('SIMULATED \u00b7 container dry-run');
    expect(badge.textContent).toContain('SANDBOXED');
    // HARD honesty rule: no case-insensitive "dry-run" ANYWHERE in the panel.
    expect(
      screen.getByTestId('config-preview-panel').textContent?.toLowerCase()
    ).not.toContain('dry-run');
  });

  it('chef failing doc still shows the note (both pass and fail)', () => {
    render(
      <ConfigPreviewPanel preview={{ ...CHEF_SUCCESS, ok: false, exit_code: 1, output_tail: 'ERR' }} />
    );

    expect(screen.getByTestId('config-preview-fail').textContent).toContain('Sandbox check failed');
    expect(screen.getByTestId('config-preview-note').textContent).toBe(CHEF_NOTE);
    expect(
      screen.getByTestId('config-preview-panel').textContent?.toLowerCase()
    ).not.toContain('dry-run');
  });

  it('chef doc WITHOUT a note (legacy cache) renders fine and omits the note block', () => {
    const { note: _note, ...legacyChef } = CHEF_SUCCESS;
    render(<ConfigPreviewPanel preview={legacyChef} />);

    expect(screen.getByTestId('config-preview-pass')).toBeInTheDocument();
    expect(screen.queryByTestId('config-preview-note')).not.toBeInTheDocument();
  });

  it('ansible docs keep the byte-identical dry-run wording and never show a note', () => {
    render(<ConfigPreviewPanel preview={SUCCESS} onRegenerate={() => {}} />);

    expect(screen.getByText('Configuration management dry-run')).toBeInTheDocument();
    expect(screen.getByTestId('config-preview-pass').textContent).toContain('Dry-run passed');
    expect(screen.getByTestId('sim-watermark-badge').textContent).toContain(
      'SIMULATED \u00b7 container dry-run'
    );
    expect(screen.queryByTestId('config-preview-note')).not.toBeInTheDocument();
  });

  it('failed ansible doc keeps the Re-run dry-run button label', () => {
    render(
      <ConfigPreviewPanel
        preview={{ ...SUCCESS, ok: false, exit_code: 2 }}
        onRegenerate={() => {}}
      />
    );

    expect(screen.getByTestId('config-preview-regenerate').textContent).toContain('Re-run dry-run');
  });

  it('failed chef doc gets the Re-run sandbox check label', () => {
    render(
      <ConfigPreviewPanel
        preview={{ ...CHEF_SUCCESS, ok: false, exit_code: 1 }}
        onRegenerate={() => {}}
      />
    );

    expect(screen.getByTestId('config-preview-regenerate').textContent).toContain(
      'Re-run sandbox check'
    );
  });

});
