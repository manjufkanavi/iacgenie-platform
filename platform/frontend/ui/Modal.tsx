// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useId, useRef } from 'react';
import { createPortal } from 'react-dom';

/**
 * HOUSE MODAL PRIMITIVE — the single implementation of "overlay + dialog" in
 * the app (EVOLUTION-PLAN §5 U1.10).
 *
 * Everything that dims the page, traps Tab, answers to Escape, ignores backdrop
 * clicks coming from INSIDE the sheet and hands focus back to whoever opened it
 * lives here and nowhere else. Screens stopped hand-rolling `fixed inset-0 …`
 * wrappers; if a screen needs a wider sheet it asks for `size`/`fluid` instead
 * of cloning the markup.
 *
 * Behaviour guarantees (asserted by tests/ModalUnification.test.tsx):
 *  - renders `role="dialog"` + `aria-modal="true"` labelled by its own title;
 *  - focuses the first sensible control on open, cycles Tab inside the sheet;
 *  - Escape and backdrop click close it (opt out with `closeOnBackdrop={false}`);
 *  - focus RETURNS to the element that opened the dialog on close/unmount;
 *  - the title is an <h2> by default so a dialog nests correctly under the
 *    page's single <h1>.
 */

export type ModalSize = 'sm' | 'md' | 'lg' | 'xl' | '2xl' | '3xl' | '4xl' | '5xl' | 'full';

interface ModalProps {
  isOpen: boolean;
  onClose: () => void;
  title?: string;
  children: React.ReactNode;
  icon?: React.ReactNode;
  /** Optional supporting line under the title. */
  subtitle?: React.ReactNode;
  size?: ModalSize;
  showCloseButton?: boolean;
  /**
   * When false the backdrop no longer closes the sheet — use it while an
   * asynchronous action is in flight so a stray click cannot lose the draft.
   * Default: true.
   */
  closeOnBackdrop?: boolean;
  /**
   * Stretch the sheet to fill the viewport (`size="full"` implies it) for
   * dense editors and diff viewers. Default: false.
   */
  fluid?: boolean;
  /** Drop the default body padding when the body brings its own chrome. */
  flush?: boolean;
  /** Heading level for `title`. Dialogs nest under the page <h1>, hence h2. */
  titleAs?: 'h1' | 'h2' | 'h3';
  /**
   * CSS selector picked for the INITIAL focus instead of "first focusable" —
   * lets a form dialog land on its first field rather than the close button.
   */
  initialFocusSelector?: string;
  /** Class appended to the dialog panel. */
  className?: string;
  /** Extra classes for the scrolling body. */
  bodyClassName?: string;
  /** Stable hook for tests/debugging. */
  'data-testid'?: string;
}

const SIZE_CLASSES: Record<ModalSize, string> = {
  sm: 'max-w-sm',
  md: 'max-w-md',
  lg: 'max-w-lg',
  xl: 'max-w-xl',
  '2xl': 'max-w-2xl',
  '3xl': 'max-w-3xl',
  '4xl': 'max-w-4xl',
  '5xl': 'max-w-5xl',
  full: 'max-w-none',
};

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

const Modal: React.FC<ModalProps> = ({
  isOpen,
  onClose,
  title,
  icon,
  subtitle,
  children,
  size = 'md',
  showCloseButton = true,
  closeOnBackdrop = true,
  fluid = false,
  flush = false,
  titleAs = 'h2',
  initialFocusSelector,
  className = '',
  bodyClassName = '',
  ...rest
}) => {
  const modalRef = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const restoreFocusRef = useRef<HTMLElement | null>(null);

  const collectFocusable = useCallback(
    (): HTMLElement[] =>
      Array.from(modalRef.current?.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR) ?? []),
    [],
  );

  // ── Focus handling: move IN on open, hand BACK to the opener on close ───────
  useEffect(() => {
    if (!isOpen) return undefined;

    const opener = (document.activeElement as HTMLElement | null) ?? null;
    restoreFocusRef.current = opener && typeof opener.focus === 'function' ? opener : null;

    const focusFirst = () => {
      const preferred = initialFocusSelector
        ? modalRef.current?.querySelector<HTMLElement>(initialFocusSelector)
        : undefined;
      const focusables = collectFocusable();
      (preferred ?? focusables[0] ?? modalRef.current)?.focus();
    };
    // Commit-phase focus: the dialog is in the document by the time effects run,
    // so moving focus NOW (rather than a frame later) keeps keyboard users from
    // tabbing into the page underneath for one paint.
    focusFirst();

    const handleTabKey = (event: KeyboardEvent) => {
      if (event.key !== 'Tab') return;
      const focusables = collectFocusable();
      if (focusables.length === 0) {
        event.preventDefault();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;

      if (event.shiftKey && (active === first || !modalRef.current?.contains(active))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (active === last || !modalRef.current?.contains(active))) {
        event.preventDefault();
        first.focus();
      }
    };

    document.addEventListener('keydown', handleTabKey);
    return () => document.removeEventListener('keydown', handleTabKey);
  }, [isOpen, collectFocusable, initialFocusSelector]);

  useEffect(() => {
    if (isOpen) return undefined;
    const previous = restoreFocusRef.current;
    restoreFocusRef.current = null;
    if (previous && typeof previous.focus === 'function' && document.contains(previous)) {
      previous.focus();
    }
    return undefined;
  }, [isOpen]);

  // ── Escape closes ──────────────────────────────────────────────────────────
  useEffect(() => {
    if (!isOpen) return undefined;

    const handleEsc = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };

    document.addEventListener('keydown', handleEsc);
    return () => document.removeEventListener('keydown', handleEsc);
  }, [isOpen, onClose]);

  // ── The page behind must not scroll while a dialog owns the screen ─────────
  useEffect(() => {
    if (!isOpen) return undefined;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = previousOverflow;
    };
  }, [isOpen]);

  if (!isOpen) return null;

  const TitleTag = titleAs;
  const stretch = fluid || size === 'full';

  // Portalled onto <body>: ANY ancestor that establishes a containing block
  // (transform/filter/contain) or a stacking context would otherwise swallow
  // this `fixed` overlay — the dialog must paint above all app chrome.
  return createPortal(
    <div
      className="fixed inset-0 z-[var(--z-modal)] flex items-center justify-center bg-slate-900/60 p-4 backdrop-blur-sm"
      data-modal-backdrop="true"
      onClick={() => {
        if (closeOnBackdrop) onClose();
      }}
      {...rest}
    >
      <div
        ref={modalRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={title ? titleId : undefined}
        tabIndex={-1}
        onClick={(event) => event.stopPropagation()}
        className={`relative flex w-full flex-col overflow-hidden border border-slate-200 bg-white shadow-xl dark:border-slate-700 dark:bg-slate-800 ${
          stretch ? 'h-full max-h-full' : 'max-h-[calc(100vh-2rem)]'
        } rounded-xl ${SIZE_CLASSES[size]} ${className}`}
      >
        {(title || icon || showCloseButton || subtitle) && (
          <div className="flex items-start justify-between gap-3 px-6 pt-6">
            <div className="flex min-w-0 items-start gap-3">
              {icon && <div className="shrink-0">{icon}</div>}
              <div className="min-w-0">
                {title && (
                  <TitleTag
                    id={titleId}
                    className={
                      titleAs === 'h3'
                        ? 'text-base font-bold text-slate-900 dark:text-slate-50'
                        : 'text-lg font-bold text-slate-900 dark:text-slate-50'
                    }
                  >
                    {title}
                  </TitleTag>
                )}
                {subtitle && (
                  <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">{subtitle}</p>
                )}
              </div>
            </div>
            {showCloseButton && (
              <button
                type="button"
                onClick={onClose}
                className="-mr-1 shrink-0 rounded-full p-2 text-slate-400 hover:bg-slate-100 focus:outline-none focus:ring-2 focus:ring-brand-primary dark:hover:bg-slate-700"
                aria-label="Close dialog"
              >
                <svg
                  xmlns="http://www.w3.org/2000/svg"
                  className="h-5 w-5"
                  fill="none"
                  viewBox="0 0 24 24"
                  stroke="currentColor"
                  aria-hidden="true"
                >
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
                </svg>
              </button>
            )}
          </div>
        )}

        <div
          className={`min-h-0 flex-1 overflow-y-auto text-sm text-slate-600 dark:text-slate-400 ${
            flush ? '' : 'px-6 pb-6'
          } ${title || icon || showCloseButton || subtitle ? 'pt-4' : 'pt-6'} ${bodyClassName}`}
        >
          {children}
        </div>
      </div>
    </div>,
    document.body,
  );
};

export default Modal;
