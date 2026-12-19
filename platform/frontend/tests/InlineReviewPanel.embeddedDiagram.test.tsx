// SPDX-License-Identifier: MPL-2.0
/**
 * T6 — InlineReviewPanel × embedded DesignReviewPanel (merged review card).
 *
 * Renders the REAL InlineReviewPanel (framer-motion works unmocked in jsdom)
 * and mocks the heavyweight DesignReviewPanel child so we can capture its
 * props. Pins:
 *   1. diagram != null → panel embeds BETWEEN the spec summary and the footer;
 *   2. exactly ONE Approve & Continue button under the diagram; abort flow intact;
 *   3. R9 — the scroll anchor hides while embedded;
 *   4. zero-change legacy rendering when the diagram props are ABSENT; an
 *      explicit diagram={null} drops the dangling scroll anchor (BUG 3);
 *   5. a PENDING diagram still embeds — the gate is `!= null`, never a
 *      `status === 'ready'` check; the diagram never blocks the review.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import InlineReviewPanel from '../pipeline/InlineReviewPanel';
import type { DiagramInfo } from '../types';

const captures = vi.hoisted(() => ({ props: undefined as any, reset: () => { captures.props = undefined; } }));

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

const LEGACY_SPEC = JSON.stringify({
  provider: 'aws',
  region: 'us-east-1',
  resources: [
    { type: 'aws_instance', name: 'web' },
    { type: 'aws_s3_bucket', name: 'assets' },
  ],
});

const DIAGRAM: DiagramInfo = {
  status: 'ready',
  artifactKey: 'artifacts/k',
  error: null,
  xml: '<mxGraphModel><root/></mxGraphModel>',
};

const follows = (a: Element, b: Element) =>
  Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

beforeEach(() => {
  captures.reset();
});

afterEach(() => {
  captures.reset();
});

describe('InlineReviewPanel — embedded diagram (T6)', () => {
  it('embeds the diagram between the spec summary and the footer when diagram != null', () => {
    const onReexported = vi.fn();
    render(
      <InlineReviewPanel
        onApprove={vi.fn()}
        onAbort={vi.fn()}
        refinedSpec={LEGACY_SPEC}
        diagram={DIAGRAM}
        sessionId="sess-1"
        onReexported={onReexported}
      />,
    );

    const stub = screen.getByTestId('design-review-panel-stub');
    expect(stub).toBeInTheDocument();
    expect(captures.props.diagram).toBe(DIAGRAM);
    expect(captures.props.sessionId).toBe('sess-1');
    expect(captures.props.onReexported).toBe(onReexported);
    expect(captures.props.embedded).toBe(true);

    // DOCUMENT ORDER: spec block → diagram stub → Approve button.
    const specNode = screen.getByTestId('services-plan-cards');
    const approveButton = screen.getByRole('button', { name: /Approve & Continue/ });
    expect(follows(specNode, stub)).toBe(true);
    expect(follows(stub, approveButton)).toBe(true);
  });

  it('single Approve & Continue directly beneath the diagram; abort flow intact', () => {
    const onApprove = vi.fn();
    const onAbort = vi.fn();
    render(
      <InlineReviewPanel
        onApprove={onApprove}
        onAbort={onAbort}
        refinedSpec={LEGACY_SPEC}
        diagram={DIAGRAM}
        sessionId="sess-1"
      />,
    );

    const approveButtons = screen
      .getAllByRole('button')
      .filter((button) => /approve & continue/i.test(button.textContent || ''));
    expect(approveButtons).toHaveLength(1);

    fireEvent.click(approveButtons[0]);
    expect(onApprove).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: /Abort Pipeline/ }));
    expect(screen.getByText('Yes, abort')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Yes, abort' }));
    expect(onAbort).toHaveBeenCalledTimes(1);
  });

  it('hides the View-architecture-diagram scroll anchor when embedded (R9)', () => {
    render(
      <InlineReviewPanel
        onApprove={vi.fn()}
        onAbort={vi.fn()}
        refinedSpec={LEGACY_SPEC}
        diagram={DIAGRAM}
        sessionId="sess-1"
      />,
    );

    expect(screen.queryByText('View architecture diagram')).toBeNull();
  });

  it('zero-change rendering when the diagram props are absent (PipelineDetailView pin)', () => {
    const onApprove = vi.fn();
    const { unmount } = render(
      <InlineReviewPanel onApprove={onApprove} onAbort={vi.fn()} refinedSpec={LEGACY_SPEC} />,
    );

    // Legacy path: no stub, anchor KEPT, Approve wired, no crash.
    expect(screen.queryByTestId('design-review-panel-stub')).not.toBeInTheDocument();
    expect(screen.queryByText('View architecture diagram')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Approve & Continue/ }));
    expect(onApprove).toHaveBeenCalledTimes(1);

    unmount();
    captures.reset();

    // diagram={null} EXPLICITLY → host tracks diagram state but has none yet.
    // The anchor is DROPPED here (BUG 3): the `#design-review-panel` scroll
    // target does not exist while the panel is unmounted, so the link would
    // dangle. Legacy hosts pass NO prop (undefined) → anchor kept (above).
    render(
      <InlineReviewPanel
        onApprove={vi.fn()}
        onAbort={vi.fn()}
        refinedSpec={LEGACY_SPEC}
        diagram={null}
      />,
    );
    expect(screen.queryByTestId('design-review-panel-stub')).not.toBeInTheDocument();
    expect(screen.queryByText('View architecture diagram')).toBeNull();
    expect(captures.props).toBeUndefined();
  });

  it('pending diagram still embeds', () => {
    render(
      <InlineReviewPanel
        onApprove={vi.fn()}
        onAbort={vi.fn()}
        refinedSpec={LEGACY_SPEC}
        diagram={{ status: 'pending' }}
        sessionId="sess-1"
      />,
    );

    // The embed gate is `diagram != null` — NOT `status === 'ready'`. A pending
    // diagram still embeds; BUG 3's approve gate separately DISABLES Approve
    // while pending (pinned in InlineReviewPanel.approveGate.test.tsx).
    expect(screen.getByTestId('design-review-panel-stub')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Approve & Continue/ })).toBeInTheDocument();
  });
});
