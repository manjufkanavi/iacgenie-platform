// SPDX-License-Identifier: MPL-2.0
/**
 * Dotted-underline term -> one-line definition popover (EVOLUTION-PLAN §5 U1.3).
 * Hover, focus and tap all reveal it; Escape hides it again. Definitions come
 * exclusively from `constants/glossary.ts` so copy can never drift.
 */

import React, { useId, useState } from 'react';
import { GLOSSARY, TERMINOLOGY } from '../constants/glossary';

export interface GlossaryTooltipProps {
  /** Canonical term, or a legacy alias that TERMINOLOGY maps onto one. */
  term: string;
  /** Text rendered inline (defaults to the term itself). */
  children?: React.ReactNode;
  className?: string;
}

/** Resolves an alias to its canonical glossary key, if any. */
export function resolveGlossaryTerm(term: string): string | null {
  if (!term) return null;
  if (GLOSSARY[term]) return term;
  const canonical = TERMINOLOGY[term];
  return canonical && GLOSSARY[canonical] ? canonical : null;
}

const GlossaryTooltip: React.FC<GlossaryTooltipProps> = ({ term, children, className = '' }) => {
  const [open, setOpen] = useState(false);
  const popoverId = useId();
  const key = resolveGlossaryTerm(term);
  const definition = key ? GLOSSARY[key] : null;

  if (!key || !definition) {
    return <span className={className}>{children ?? term}</span>;
  }

  return (
    <span className={`relative inline-block ${className}`}>
      <button
        type="button"
        aria-describedby={open ? popoverId : undefined}
        aria-expanded={open}
        data-testid={`glossary-term-${key.toLowerCase()}`}
        onMouseEnter={() => setOpen(true)}
        onMouseLeave={() => setOpen(false)}
        onFocus={() => setOpen(true)}
        onBlur={() => setOpen(false)}
        onClick={() => setOpen((prev) => !prev)}
        onKeyDown={(event) => {
          if (event.key === 'Escape') setOpen(false);
        }}
        className="border-b border-dotted border-slate-400 dark:border-slate-500 cursor-help focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary rounded-sm"
      >
        {children ?? key}
      </button>
      {open && (
        <span
          role="tooltip"
          id={popoverId}
          data-testid="glossary-tooltip"
          className="absolute left-0 bottom-full z-50 mb-2 w-64 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 p-2.5 text-xs font-normal normal-case tracking-normal text-slate-600 dark:text-slate-300 shadow-lg"
        >
          <strong className="block text-slate-900 dark:text-slate-100 mb-0.5">{key}</strong>
          {definition}
        </span>
      )}
    </span>
  );
};

export default GlossaryTooltip;
