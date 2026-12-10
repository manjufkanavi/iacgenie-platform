// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useId, useState } from 'react';
import { cn } from '@/lib/utils';
import { roleBlurb, type Role } from '../constants/roles';

/**
 * Tiny hover/focus popover used everywhere a role (or any short capability
 * sentence) needs explaining — EVOLUTION-PLAN §5 U1.11.
 *
 * Accessibility contract:
 *  - the trigger is keyboard reachable (`tabIndex={0}`) and announces itself
 *    through `aria-describedby`, so a screen-reader user hears the SAME blurb a
 *    mouse user sees on hover;
 *  - Escape dismisses, blur/mouseleave dismisses;
 *  - the bubble is permanently in the DOM (hidden when closed) so the
 *    `aria-describedby` reference never dangles.
 */
export interface RoleTooltipProps {
  /** Sentence revealed on hover/focus. Defaults to the canonical role blurb. */
  text?: string;
  /** Raw role value; used to derive `text` when it is omitted. */
  role?: Role | string | null;
  children: React.ReactNode;
  className?: string;
  /** Extra classes for the bubble itself. */
  bubbleClassName?: string;
}

const RoleTooltip: React.FC<RoleTooltipProps> = ({
  text,
  role,
  children,
  className,
  bubbleClassName,
}) => {
  const id = useId();
  const [open, setOpen] = useState(false);
  const body = text ?? (role != null && role !== '' ? roleBlurb(role) : '');

  const show = useCallback(() => setOpen(true), []);
  const hide = useCallback(() => setOpen(false), []);

  if (!body) return <>{children}</>;

  return (
    <span className={cn('relative inline-flex', className)}>
      <span
        tabIndex={0}
        aria-describedby={id}
        onFocus={show}
        onBlur={hide}
        onMouseEnter={show}
        onMouseLeave={hide}
        onKeyDown={(event) => {
          if (event.key === 'Escape') hide();
        }}
        className="inline-flex rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary/60"
      >
        {children}
      </span>
      <span
        role="tooltip"
        id={id}
        hidden={!open}
        className={cn(
          'absolute left-0 bottom-full z-50 mb-2 w-max max-w-[16rem] rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium normal-case tracking-normal text-slate-600 shadow-lg dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300',
          bubbleClassName,
        )}
      >
        {body}
      </span>
    </span>
  );
};

export default RoleTooltip;
