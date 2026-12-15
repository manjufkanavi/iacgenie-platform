// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R2 — ConfirmDialog: the lightweight destructive-confirm primitive.
 *
 * Pinned here: dialog semantics (role + aria-modal + label), focus lands on the
 * SAFE action (Cancel), Escape/backdrop dismiss without confirming, Tab stays
 * inside the sheet, focus returns to the opener, nothing renders while closed.
 */
import React, { useState } from 'react';
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import ConfirmDialog from '../ui/ConfirmDialog';

type DialogProps = React.ComponentProps<typeof ConfirmDialog>;

const renderDialog = (props: Partial<DialogProps> = {}) =>
  render(
    <ConfirmDialog
      isOpen
      onClose={vi.fn()}
      onConfirm={vi.fn()}
      title="Delete Deployment"
      description="Are you sure? This action cannot be undone."
      confirmLabel="Delete"
      {...props}
    />,
  );

beforeEach(() => {
  vi.clearAllMocks();
});

describe('ConfirmDialog', () => {
  it('announces itself as a modal dialog labelled by its title', () => {
    renderDialog();
    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    expect(screen.getByRole('heading', { level: 2, name: /delete deployment/i })).toBeInTheDocument();
  });

  it('lands focus on the safe CANCEL button, not the destructive one', async () => {
    renderDialog();
    await waitFor(() => expect(document.activeElement as HTMLElement).toHaveTextContent(/^cancel$/i));
  });

  it('closes on Escape without ever confirming', async () => {
    const onClose = vi.fn();
    const onConfirm = vi.fn();
    renderDialog({ onClose, onConfirm });
    await userEvent.keyboard('{Escape}');
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it('dismisses on a backdrop click without confirming', async () => {
    const onClose = vi.fn();
    renderDialog({ onClose });
    const dialog = screen.getByRole('dialog');
    await userEvent.click(dialog.parentElement as HTMLElement);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('confirms through onConfirm', async () => {
    const onConfirm = vi.fn();
    renderDialog({ onConfirm });
    await userEvent.click(screen.getByRole('button', { name: /^delete$/i }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('keeps Tab inside the sheet', async () => {
    renderDialog();
    await waitFor(() => expect(document.activeElement as HTMLElement).toHaveTextContent(/^cancel$/i));
    await userEvent.tab();
    expect(document.activeElement as HTMLElement).toHaveTextContent(/^delete$/i);
    await userEvent.tab();
    expect(document.activeElement as HTMLElement).toHaveTextContent(/^cancel$/i);
  });

  it('hands focus back to the trigger when it closes', async () => {
    const Harness = () => {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setOpen(true)}>Tear down</button>
          <ConfirmDialog
            isOpen={open}
            onClose={() => setOpen(false)}
            onConfirm={vi.fn()}
            title="Delete Deployment"
            confirmLabel="Delete"
          />
        </>
      );
    };
    render(<Harness />);
    const trigger = screen.getByRole('button', { name: /tear down/i });
    await userEvent.click(trigger);
    await waitFor(() => expect(screen.getByRole('dialog')).toBeInTheDocument());
    await userEvent.keyboard('{Escape}');
    await waitFor(() => expect(document.activeElement).toBe(trigger));
  });

  it('renders nothing at all while closed', () => {
    renderDialog({ isOpen: false });
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
