// SPDX-License-Identifier: MPL-2.0
/**
 * SettingsSection — the house section primitive for settings surfaces.
 *
 * One card chrome (Linear/Vercel-grade restraint): title + optional description
 * up top, arbitrary body, optional right-aligned actions row above a hairline.
 * Hierarchy comes from weight/size/spacing only — no gradients, no shadows
 * beyond the base card, one accent at most.
 *
 * Props:
 *  - title: required heading (h2, semibold).
 *  - description: optional supporting sentence under the title.
 *  - icon: optional leading lucide node, rendered slate-400 at its own size.
 *  - children: the section body.
 *  - footer: optional actions row, right-aligned on >=sm, stacked on phones.
 *  - tone: 'danger' swaps the border for the red family (destructive panels).
 *  - dense: px-4 paddings instead of the roomier px-6.
 *
 * Ships UNUSED in the current pass (panels are untouched) — documented pattern
 * for future panel rewrites.
 */
import React from 'react';

export interface SettingsSectionProps {
  title: string;
  description?: string;
  /** Optional leading 20px lucide icon, rendered slate-400. */
  icon?: React.ReactNode;
  children: React.ReactNode;
  /** Right-aligned actions row, rendered above a border-t. */
  footer?: React.ReactNode;
  /** 'danger' → destructive-section border treatment. */
  tone?: 'default' | 'danger';
  /** px-4 paddings instead of px-6. */
  dense?: boolean;
  className?: string;
  'data-testid'?: string;
}

const SettingsSection: React.FC<SettingsSectionProps> = ({
  title,
  description,
  icon,
  children,
  footer,
  tone = 'default',
  dense = false,
  className = '',
  'data-testid': testId,
}) => {
  const borderClass =
    tone === 'danger' ? 'border-red-200 dark:border-red-900/50' : 'border-slate-200 dark:border-slate-700';
  const bodyPadding = dense ? 'px-4' : 'px-6';

  return (
    <section
      data-testid={testId}
      className={`rounded-xl border shadow-sm bg-white dark:bg-slate-800 ${borderClass} ${className}`}
    >
      <div className={`${bodyPadding} py-5`}>
        <div className="flex items-start gap-2.5">
          {icon && (
            <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center text-slate-400" aria-hidden="true">
              {icon}
            </span>
          )}
          <div className="min-w-0">
            <h2 className="text-base font-semibold text-slate-900 dark:text-slate-50">{title}</h2>
            {description && (
              <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">{description}</p>
            )}
          </div>
        </div>
        <div className="mt-4">{children}</div>
      </div>
      {footer && (
        <footer className="border-t border-slate-200 dark:border-slate-700 px-6 py-4 flex flex-col-reverse gap-3 sm:flex-row sm:justify-end">
          {footer}
        </footer>
      )}
    </section>
  );
};

export default SettingsSection;
