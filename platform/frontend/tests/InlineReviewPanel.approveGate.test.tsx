// SPDX-License-Identifier: MPL-2.0
/**
 * BUG 3 — diagram-aware Approve gate. Hosts that pass NO diagram prop (legacy
 * PipelineDetailView usage) keep byte-identical behavior; hosts that pass one
 * get: disabled+spinner while pending/null, enabled+warning on error, enabled
 * + "taking longer than expected" after the gate window expires.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import InlineReviewPanel from '../pipeline/InlineReviewPanel';
import type { DiagramInfo } from '../types';

const captures = vi.hoisted(() => ({ props: undefined as any }));

vi.mock('../pipeline/DesignReviewPanel', async () => {
  const { createElement } = await import('react');
  return {
    __esModule: true,
    default: (props: any) => {
      captures.props = props;
      return createElement('div', { 'data-testid': 'design-review-panel-stub' });
    },
  };
});

const LEGACY_SPEC = JSON.stringify({ provider: 'aws', region: 'us-east-1', resources: [] });

const renderPanel = (diagram?: DiagramInfo | null, gateWindowMs?: number) => {
  const onApprove = vi.fn();
  render(
    <InlineReviewPanel
      onApprove={onApprove}
      onAbort={vi.fn()}
      refinedSpec={LEGACY_SPEC}
      diagram={diagram}
      sessionId="sess-gate"
      gateWindowMs={gateWindowMs}
    />
  );
  const approve = screen.getAllByRole('button').find((b) => /approve & continue/i.test(b.textContent || ''))!;
  return { onApprove, approve };
};

describe('InlineReviewPanel — approve gate (BUG 3)', () => {
  it('pending diagram disables Approve with an honest progress note', () => {
    const { approve, onApprove } = renderPanel({ status: 'pending' });
    expect(approve).toBeDisabled();
    expect(screen.getByTestId('approve-gate-spinner')).toBeInTheDocument();
    expect(screen.getByTestId('approve-gate-note')).toHaveTextContent(/still rendering/i);
    fireEvent.click(approve);
    expect(onApprove).not.toHaveBeenCalled();
  });

  it('null diagram (host tracking, none yet) disables Approve and drops the dangling anchor', () => {
    const { approve } = renderPanel(null);
    expect(approve).toBeDisabled();
    expect(screen.queryByText('View architecture diagram')).toBeNull();
  });

  it('ready diagram enables Approve normally', () => {
    const { approve } = renderPanel({ status: 'ready', xml: '<mxGraphModel><root/></mxGraphModel>' });
    expect(approve).not.toBeDisabled();
    expect(screen.queryByTestId('approve-gate-note')).toHaveTextContent(/resumes the pipeline automatically/i);
  });

  it('error diagram enables Approve with the proceeds-without-it warning', () => {
    const { approve } = renderPanel({ status: 'error', error: 'sidecar unreachable' });
    expect(approve).not.toBeDisabled();
    expect(screen.getByTestId('approve-gate-note')).toHaveTextContent(/approving proceeds without it/i);
  });

  it('legacy host (no diagram prop) keeps Approve enabled AND the scroll anchor', () => {
    const { approve } = renderPanel(undefined);
    expect(approve).not.toBeDisabled();
    expect(screen.getByText('View architecture diagram')).toBeInTheDocument();
  });

  it('gate window expiry unlocks Approve with the longer-than-expected warning', async () => {
    const { approve } = renderPanel({ status: 'pending' }, 40);
    expect(approve).toBeDisabled();
    await waitFor(() => expect(approve).not.toBeDisabled(), { timeout: 2_000 });
    expect(screen.getByTestId('approve-gate-note')).toHaveTextContent(/taking longer than expected/i);
  });
});
