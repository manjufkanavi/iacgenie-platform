// SPDX-License-Identifier: MPL-2.0
import Button from './Button';
import { cn } from '@/lib/utils';
import type { ComponentType, SVGProps } from 'react';

interface EmptyStateProps {
  icon: ComponentType<SVGProps<SVGSVGElement>>;
  title: string;
  description: string;
  actionLabel?: string;
  onAction?: () => void;
  secondaryActionLabel?: string;
  onSecondaryAction?: () => void;
  className?: string;
}

export function EmptyState({
  icon: Icon,
  title,
  description,
  actionLabel,
  onAction,
  secondaryActionLabel,
  onSecondaryAction,
  className
}: EmptyStateProps) {
  return (
    // U1.13 — one component, two densities: roomier type and full-width,
    // thumb-sized actions on phones; the desktop composition is untouched.
    <div className={cn('flex flex-col items-center justify-center px-4 py-10 text-center sm:py-16 max-w-lg mx-auto', className)}>
      <div className="flex items-center justify-center h-12 w-12 rounded-xl bg-brand-primary-subtle border border-brand-primary-border/30 text-brand-primary dark:bg-slate-800 dark:border-slate-700 dark:text-brand-primary">
        <Icon className="h-6 w-6" strokeWidth={1.5} />
      </div>
      <h3 className="mt-5 text-lg font-bold text-slate-900 dark:text-slate-50 tracking-tight sm:text-xl">{title}</h3>
      <p className="mt-2 text-[15px] text-slate-500 dark:text-slate-400 max-w-sm leading-relaxed sm:text-sm">{description}</p>
      
      {(actionLabel || secondaryActionLabel) && (
        <div className="mt-6 flex w-full flex-col items-stretch gap-3 sm:w-auto sm:flex-row sm:items-center">
          {actionLabel && onAction && (
            <Button variant="primary" onClick={onAction} className="min-h-[44px] w-full sm:w-auto">
              {actionLabel}
            </Button>
          )}
          {secondaryActionLabel && onSecondaryAction && (
            <button
              onClick={onSecondaryAction}
              className="min-h-[44px] text-sm font-semibold text-brand-primary hover:text-brand-primary-hover active:text-brand-primary-active transition-colors px-4 py-2 sm:min-h-0"
            >
              {secondaryActionLabel}
            </button>
          )}
        </div>
      )}
    </div>
  );
}
