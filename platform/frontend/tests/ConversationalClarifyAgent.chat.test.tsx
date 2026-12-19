// SPDX-License-Identifier: MPL-2.0
/**
 * T5 — ConversationalClarifyAgent chat-window contracts.
 *
 * Pins the messaging-style chat shell (fixed-height flex column, agent-left /
 * user-right bubbles, numbered options INSIDE the agent bubble, pinned input
 * dock) plus the honest progress strip between the scroll area and the dock.
 * Also locks the props surface {questions, options?, onSubmit, onCancel,
 * isLoading?} and the interaction contracts: onSubmit("", optionValue) for
 * picks, onSubmit(text) for freeform, digit 1–9 global selection, Skip.
 */
import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import ConversationalClarifyAgent from '../pipeline/ConversationalClarifyAgent';

type Props = React.ComponentProps<typeof ConversationalClarifyAgent>;

const OPTIONS: Props['options'] = [
  { label: 'us-west-2', value: 'usw2' },
  { label: 'eu-west-1', value: 'euw1' },
];

const getInput = () => document.getElementById('clarify-input') as HTMLTextAreaElement;

const renderAgent = (props: Partial<Props> = {}) => {
  const onSubmit = vi.fn();
  const onCancel = vi.fn();
  const utils = render(
    <ConversationalClarifyAgent questions={[]} onSubmit={onSubmit} onCancel={onCancel} {...props} />
  );
  return { ...utils, onSubmit, onCancel };
};

describe('ConversationalClarifyAgent — chat shell', () => {
  it('renders a fixed-height shell with a scrollable area ordered before the progressbar and input dock', () => {
    const { container } = renderAgent({ questions: ['Which region?'], options: OPTIONS });

    // Fixed-height chat shell (~65vh capped) — plain div, not an amber Card.
    const shell = container.querySelector('[class*="h-[min(65vh,560px)]"]');
    expect(shell).not.toBeNull();

    // Scroll area owns the overflow.
    const scrollArea = container.querySelector('[class*="overflow-y-auto"]');
    expect(scrollArea).not.toBeNull();

    // DOM order: scroll-area → progressbar → input dock.
    const progressbar = screen.getByRole('progressbar');
    const textarea = getInput();
    expect(textarea).not.toBeNull();
    const FOLLOWING = Node.DOCUMENT_POSITION_FOLLOWING;
    expect(scrollArea!.compareDocumentPosition(progressbar) & FOLLOWING).toBeTruthy();
    expect(progressbar.compareDocumentPosition(textarea) & FOLLOWING).toBeTruthy();
  });

  it('renders agent bubbles left and user bubbles right (flex-row-reverse) after sending typed text', () => {
    renderAgent({ questions: ['Which region should this run in?'] });
    expect(screen.getByText('Which region should this run in?')).toBeInTheDocument();

    fireEvent.change(getInput(), { target: { value: 'us-east-1' } });
    fireEvent.keyDown(getInput(), { key: 'Enter' });

    const userRow = document.querySelector('[class*="flex-row-reverse"]');
    expect(userRow).not.toBeNull();
    expect(userRow!.textContent).toContain('us-east-1');
  });

  it('renders numbered options inside the agent bubble and resolves picks back to their label', () => {
    const { onSubmit } = renderAgent({ questions: ['Which region?'], options: OPTIONS });

    // Numbered buttons live INSIDE the agent bubble (bubble wraps question + options).
    const questionText = screen.getByText('Which region?');
    const bubble = questionText.parentElement;
    const option2 = screen.getByRole('button', { name: /eu-west-1/ });
    expect(option2).toBeInTheDocument();
    expect(bubble).toContainElement(option2);
    expect(screen.getByText('1')).toBeInTheDocument();
    expect(screen.getByText('2')).toBeInTheDocument();

    fireEvent.click(option2);
    expect(onSubmit).toHaveBeenCalledWith('', 'euw1');

    // The user bubble shows the resolved LABEL, not the raw value.
    const userRow = document.querySelector('[class*="flex-row-reverse"]');
    expect(userRow!.textContent).toContain('eu-west-1');
  });

  it('supports global digit keys, ignores them while loading, and never hijacks typing targets', () => {
    const questions = ['Which region?'];
    const onSubmit = vi.fn();
    const onCancel = vi.fn();
    const { rerender } = render(
      <ConversationalClarifyAgent questions={questions} options={OPTIONS} onSubmit={onSubmit} onCancel={onCancel} />
    );

    fireEvent.keyDown(window, { key: '2' });
    expect(onSubmit).toHaveBeenCalledWith('', 'euw1');
    expect(onSubmit).toHaveBeenCalledTimes(1);

    // Digits ignored while isLoading.
    rerender(
      <ConversationalClarifyAgent
        questions={questions}
        options={OPTIONS}
        onSubmit={onSubmit}
        onCancel={onCancel}
        isLoading
      />
    );
    fireEvent.keyDown(window, { key: '2' });
    expect(onSubmit).toHaveBeenCalledTimes(1);

    // Digits typed into the textarea must NOT fire a pick (target guard).
    rerender(
      <ConversationalClarifyAgent
        questions={questions}
        options={OPTIONS}
        onSubmit={onSubmit}
        onCancel={onCancel}
      />
    );
    fireEvent.keyDown(getInput(), { key: '2' });
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it('Skip questions calls onCancel under the honest accessible name', () => {
    const { onCancel } = renderAgent({ questions: ['Which region?'] });
    const skip = screen.getByRole('button', { name: 'Skip clarification questions and continue' });
    fireEvent.click(skip);
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(skip).toHaveTextContent('Skip questions');
  });

  it('preserves the Thinking indicator and waiting placeholder before the first question', () => {
    renderAgent({ questions: [] });
    const statuses = screen.getAllByRole('status');
    const thinking = statuses.find((el) => el.textContent?.includes('Thinking…'));
    expect(thinking).toBeDefined();
    expect(screen.getByPlaceholderText('Waiting for the agent…')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Send Answer' })).toBeDisabled();
  });
});

describe('ConversationalClarifyAgent — progress strip', () => {
  const answerViaInput = (text: string) => {
    fireEvent.change(getInput(), { target: { value: text } });
    fireEvent.keyDown(getInput(), { key: 'Enter' });
  };

  it('shows a determinate 50% fill and the honest "~M" fraction once one of two questions is answered', () => {
    renderAgent({ questions: ['q1', 'q2'] });
    answerViaInput('answer-one');

    const bar = screen.getByRole('progressbar');
    expect(bar).toHaveAttribute('aria-valuemin', '0');
    expect(bar).toHaveAttribute('aria-valuemax', '100');
    expect(bar).toHaveAttribute('aria-valuenow', '50');

    const label = 'Refining spec — question 2 of ~2';
    // Visible label + sr-only announcer mirror the same string.
    expect(screen.getAllByText(label)).toHaveLength(2);
  });

  it('caps the fill at 95% and hides the fraction when only one question was ever seen', () => {
    renderAgent({ questions: ['q1'] });
    answerViaInput('answer-one');

    const bar = screen.getByRole('progressbar');
    expect(bar).toHaveAttribute('aria-valuenow', '95');
    expect(screen.getAllByText('Refining your spec…')).toHaveLength(2);
  });

  it('switches to an indeterminate shimmer (aria-busy, no valuenow) when loading with everything answered', () => {
    const questions = ['q1'];
    const onSubmit = vi.fn();
    const onCancel = vi.fn();
    const { rerender } = render(
      <ConversationalClarifyAgent questions={questions} onSubmit={onSubmit} onCancel={onCancel} />
    );
    answerViaInput('answer-one');

    rerender(
      <ConversationalClarifyAgent
        questions={questions}
        onSubmit={onSubmit}
        onCancel={onCancel}
        isLoading
      />
    );

    const bar = screen.getByRole('progressbar');
    expect(bar).toHaveAttribute('aria-busy', 'true');
    expect(bar).not.toHaveAttribute('aria-valuenow');
    expect(document.querySelector('.animate-shimmer')).not.toBeNull();
    expect(screen.getAllByText('Refining your spec…')).toHaveLength(2);
  });
});

describe('ConversationalClarifyAgent — props surface', () => {
  it('renders correctly with options omitted (defaults to []) — interface locked at five props', () => {
    render(<ConversationalClarifyAgent questions={['Which region?']} onSubmit={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getByText('Refining your infrastructure…')).toBeInTheDocument();
    expect(screen.getByText('Which region?')).toBeInTheDocument();
    expect(screen.getByPlaceholderText('Type your answer…')).toBeInTheDocument();
    // No option buttons — only Skip + Send exist.
    expect(screen.getAllByRole('button')).toHaveLength(2);
  });
});
