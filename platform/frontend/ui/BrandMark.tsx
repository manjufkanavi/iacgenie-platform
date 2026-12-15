// SPDX-License-Identifier: MPL-2.0
import React from 'react';
import { Sparkles } from 'lucide-react';
import { cn } from '../lib/utils';

export type BrandMarkSize = 'sm' | 'md' | 'lg';

const TILE_BY_SIZE: Record<BrandMarkSize, string> = {
  sm: 'h-6 w-6',
  md: 'h-8 w-8',
  lg: 'h-10 w-10',
};

// Glyph stays at 50% of the tile, matching the auth-page marks (h-8 glyph in
// an h-16 tile) so it never crowds the rounded corners.
const ICON_BY_SIZE: Record<BrandMarkSize, string> = {
  sm: 'h-3 w-3',
  md: 'h-4 w-4',
  lg: 'h-5 w-5',
};

interface BrandMarkProps {
  size?: BrandMarkSize;
  withWordmark?: boolean;
  className?: string;
  wordmarkClassName?: string;
}

const BrandMark: React.FC<BrandMarkProps> = ({
  size = 'md',
  withWordmark = false,
  className,
  wordmarkClassName,
}) => (
  <>
    <div
      data-testid="brand-mark"
      role={withWordmark ? undefined : 'img'}
      aria-label={withWordmark ? undefined : 'Iacgenie'}
      aria-hidden={withWordmark || undefined}
      className={cn(
        'rounded-lg bg-gradient-to-br from-brand-primary to-amber-500 flex items-center justify-center text-white flex-shrink-0',
        TILE_BY_SIZE[size],
        className,
      )}
    >
      <Sparkles className={ICON_BY_SIZE[size]} aria-hidden="true" />
    </div>
    {withWordmark && (
      <span className={cn('text-slate-900 dark:text-slate-50', wordmarkClassName)}>
        Iacgenie
      </span>
    )}
  </>
);

export default BrandMark;
