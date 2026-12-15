// SPDX-License-Identifier: MPL-2.0
import React, { useEffect, useId, useRef } from 'react';
import { createPortal } from 'react-dom';
import { AnimatePresence, motion } from 'framer-motion';
import { AlertTriangle } from 'lucide-react';
import { cn } from '../lib/utils';

/**
 * UX-R2 — lightweight confirmation dialog for destructive actions that do not
 * need ui/DeleteConfirmModal's type-the-word ritual. Portalled like ui/Modal so
 * no ancestor stacking context can swallow it; the app-level
 * <MotionConfig reducedMotion="user"> (App.tsx) downgrades the animation when
 * the OS asks for reduced motion.
 */

export interface ConfirmDialogProps {
  isOpen: boolean;
  onClose: () => void;
  onConfirm: () => void;
  title?: string;
  description?: React.ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  /** 'danger' (default) paints the confirm action red; 'neutral' for non-destructive confirms. */
  variant?: 'danger' | 'neutral';
}

const FOCUSABLE_SELECTOR = 'button:not([disabled])';

const ConfirmDialog: React.FC<ConfirmDialogProps> = ({
  isOpen,
  onClose,
  onConfirm,
  title = 'Are you sure?',
  description,
  confirmLabel = 'Confirm',
  cancelLabel = 'Cancel',
  variant = 'danger',
}) => {
  const panelRef = useRef<HTMLDivElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const restoreFocusRef = useRef<HTMLElement | null>(null);
  const titleId = useId();

  // Focus lands on CANCEL (the safe action) and returns to the opener on close.
  useEffect(() => {
    if (!isOpen) return undefined;
    const opener = (document.activeElement as HTMLElement | null) ?? null;
    restoreFocusRef.current = opener && typeof opener.focus === 'function' ? opener : null;
    cancelRef.current?.focus();
    return () => {
      const previous = restoreFocusRef.current;
      restoreFocusRef.current = null;
      if (previous && typeof previous.focus === 'function' && document.contains(previous)) {
        previous.focus();
      }
    };
  }, [isOpen]);

  // Escape closes; Tab stays inside the sheet (house Modal discipline).
  useEffect(() => {
    if (!isOpen) return undefined;
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        onClose();
        return;
      }
      if (event.key !== 'Tab') return;
      const focusables = Array.from(panelRef.current?.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR) ?? []);
      if (focusables.length === 0) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (event.shiftKey && (active === first || !panelRef.current?.contains(active))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (active === last || !panelRef.current?.contains(active))) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener('keydown', handleKey);
    return () => document.removeEventListener('keydown', handleKey);
  }, [isOpen, onClose]);

  // The page behind must not scroll while the dialog owns the screen.
  useEffect(() => {
    if (!isOpen) return undefined;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = previousOverflow;
    };
  }, [isOpen]);

  const confirmClasses =
    variant === 'danger'
      ? 'bg-status-failed text-white hover:bg-red-600 active:bg-red-700 focus:ring-status-failed border border-status-failed dark:bg-red-500 dark:hover:bg-red-400 dark:border-red-500'
      : 'bg-brand-primary text-white border-brand-primary hover:bg-brand-primary-hover focus:ring-brand-primary';

  return createPortal(
    <AnimatePresence>
      {isOpen && (
        <motion.div
          className="fixed inset-0 z-[var(--z-modal)] flex items-center justify-center bg-slate-900/60 p-4 backdrop-blur-sm"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.15, ease: 'easeOut' }}
          onClick={onClose}
        >
          <motion.div
            ref={panelRef}
            role="dialog"
            aria-modal="true"
            aria-labelledby={titleId}
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.95 }}
            transition={{ duration: 0.18, ease: 'easeOut' }}
            onClick={(event) => event.stopPropagation()}
            className="w-full max-w-sm rounded-xl border border-slate-200 bg-white p-6 shadow-xl dark:border-slate-700 dark:bg-slate-800"
          >
            <div className="flex items-start gap-3">
              <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-red-100 dark:bg-red-950">
                <AlertTriangle className="h-5 w-5 text-red-500 dark:text-red-400" aria-hidden="true" />
              </div>
              <div className="min-w-0">
                <h2 id={titleId} className="text-lg font-bold text-slate-900 dark:text-slate-50">
                  {title}
                </h2>
                {description && (
                  <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">{description}</p>
                )}
              </div>
            </div>
            <div className="mt-6 flex items-center justify-end gap-3">
              <button
                ref={cancelRef}
                type="button"
                onClick={onClose}
                className="rounded-lg border border-slate-200 bg-slate-100 px-4 py-2 text-sm font-semibold text-slate-700 transition-colors hover:bg-slate-200 focus:outline-none focus:ring-2 focus:ring-brand-primary dark:border-slate-600 dark:bg-slate-700 dark:text-slate-300 dark:hover:bg-slate-600"
              >
                {cancelLabel}
              </button>
              <button
                type="button"
                onClick={onConfirm}
                className={cn(
                  'rounded-lg px-4 py-2 text-sm font-semibold transition-colors focus:outline-none focus:ring-2',
                  confirmClasses,
                )}
              >
                {confirmLabel}
              </button>
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>,
    document.body,
  );
};

export default ConfirmDialog;
