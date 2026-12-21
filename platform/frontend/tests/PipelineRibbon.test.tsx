// SPDX-License-Identifier: MPL-2.0
/**
 * T6 — PipelineRibbon CTA contract: single cta, hybrid ctaStack rows, inline
 * disabled reasons, overflow slot, segmented pane switching, pulse counter.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import PipelineRibbon from '../ui/PipelineRibbon';
import type { RibbonCta, RibbonSection } from '../ui/PipelineRibbon';

const sections: RibbonSection[] = [
  { id: 'pipeline', label: 'Pipeline', content: <div>pipeline-body</div> },
  { id: 'plan', label: 'Plan', content: <div>plan-body</div> },
];

const baseProps = {
  statusLine: '3/6 stages passed',
  sections,
};

describe('PipelineRibbon — T6 CTA stack + overflow', () => {
  it('renders a single cta with label; disabled state exposes the inline reason', () => {
    const onClick = vi.fn();
    const cta: RibbonCta = {
      label: 'Approve & Apply',
      onClick,
      disabled: true,
      disabledReason: 'Approve the plan first.',
    };
    render(<PipelineRibbon {...baseProps} cta={cta} />);

    const button = screen.getByRole('button', { name: 'Approve & Apply' });
    expect(button).toBeDisabled();
    fireEvent.click(button); // disabled — handler must not fire
    expect(onClick).not.toHaveBeenCalled();

    expect(screen.getByTestId('ribbon-cta-reason').textContent).toBe('Approve the plan first.');
  });

  it('enabled cta hides the reason and fires onClick', () => {
    const onClick = vi.fn();
    render(
      <PipelineRibbon {...baseProps} cta={{ label: 'Converge', summary: <span>simulated convergence</span>, onClick }} />
    );
    expect(screen.queryByTestId('ribbon-cta-reason')).toBeNull();
    expect(screen.getByText('simulated convergence')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Converge' }));
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it('ctaStack renders one stacked row per CTA with inline reasons', () => {
    const infraClick = vi.fn();
    const cmClick = vi.fn();
    const stack: RibbonCta[] = [
      {
        label: 'Approve & Apply',
        onClick: infraClick,
        disabled: false,
      },
      {
        label: 'Run playbook',
        onClick: cmClick,
        disabled: true,
        disabledReason: 'Infrastructure apply must succeed before configuration runs.',
      },
    ];
    render(<PipelineRibbon {...baseProps} ctaStack={stack} />);

    expect(screen.getByTestId('ribbon-cta-row-0')).toBeInTheDocument();
    expect(screen.getByTestId('ribbon-cta-row-1')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Approve & Apply' })).not.toBeDisabled();
    expect(screen.getByRole('button', { name: 'Run playbook' })).toBeDisabled();
    expect(screen.getByTestId('ribbon-cta-reason').textContent).toBe(
      'Infrastructure apply must succeed before configuration runs.'
    );
    // Single cta is NOT rendered when the stack replaces it.
    fireEvent.click(screen.getByRole('button', { name: 'Approve & Apply' }));
    expect(infraClick).toHaveBeenCalledTimes(1);
    expect(cmClick).not.toHaveBeenCalled();
  });

  it('overflow slot renders inside the ribbon bar', () => {
    render(
      <PipelineRibbon
        {...baseProps}
        overflow={
          <div>
            <button type="button" data-testid="ribbon-overflow-trigger">⋯</button>
            <button type="button">Deploy…</button>
          </div>
        }
      />
    );
    const ribbon = screen.getByTestId('pipeline-ribbon');
    expect(screen.getByTestId('ribbon-overflow-trigger')).toBeInTheDocument();
    expect(ribbon).toContainElement(screen.getByTestId('ribbon-overflow-trigger'));
    expect(screen.getByRole('button', { name: 'Deploy…' })).toBeInTheDocument();
  });

  it('segmented control switches ribbon-pane-* after expanding', () => {
    render(<PipelineRibbon {...baseProps} />);
    // Collapsed by default: bodies stay mounted but hidden.
    const body = screen.getByTestId('ribbon-body');
    expect(body).toHaveStyle({ display: 'none' });

    fireEvent.click(screen.getByTestId('ribbon-toggle'));
    expect(body).not.toHaveStyle({ display: 'none' });

    expect(screen.getByTestId('ribbon-pane-pipeline')).toBeInTheDocument();
    expect(screen.getByTestId('ribbon-pane-plan')).toHaveAttribute('aria-hidden', 'true');
    fireEvent.click(screen.getByTestId('ribbon-section-plan'));
    expect(screen.getByTestId('ribbon-pane-plan')).toHaveAttribute('aria-hidden', 'false');
    expect(screen.getByTestId('ribbon-pane-pipeline')).toHaveAttribute('aria-hidden', 'true');
  });

  it('pulse increments toggle animate-pulse and expose data-pulse', () => {
    const { rerender } = render(<PipelineRibbon {...baseProps} pulse={0} />);
    const ribbon = screen.getByTestId('pipeline-ribbon');
    expect(ribbon.getAttribute('data-pulse')).toBe('0');
    expect(ribbon.className).not.toContain('animate-pulse');

    rerender(<PipelineRibbon {...baseProps} pulse={1} />);
    expect(screen.getByTestId('pipeline-ribbon').getAttribute('data-pulse')).toBe('1');
    expect(screen.getByTestId('pipeline-ribbon').className).toContain('animate-pulse');
  });
});
