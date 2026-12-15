// SPDX-License-Identifier: MPL-2.0
/**
 * P2-2 — ONE provider color language for the whole platform.
 *
 * The same cloud provider must look like the SAME cloud provider everywhere:
 * deployment rows, recipe badges and analytics series all pull their hue from
 * this module so "AWS is amber" never silently becomes "AWS is orange here".
 *
 * Every token ships a dark-mode counterpart so contrast never collapses when
 * the theme flips.
 */

export type KnownProvider = 'aws' | 'gcp' | 'azure' | 'localstack';

export interface ProviderColors {
  /** Text/foreground tailwind class (light mode). */
  text: string;
  /** Solid background tailwind class (light mode) — dots, chips, series fills. */
  bg: string;
  /** Dark-mode text variant. */
  darkText: string;
  /** Dark-mode background variant. */
  darkBg: string;
  /** Soft badge classes (tinted chip like the recipe category badges). */
  badge: string;
  /** Raw hex for SVG `fill`/`stroke` attributes Tailwind classes cannot reach. */
  hex: string;
}

export const PROVIDER_COLORS: Record<KnownProvider, ProviderColors> = {
  aws: {
    text: 'text-amber-500',
    bg: 'bg-amber-500',
    darkText: 'dark:text-amber-400',
    darkBg: 'dark:bg-amber-400',
    badge: 'bg-amber-100 text-amber-700 dark:bg-amber-900/40 dark:text-amber-300',
    hex: '#f59e0b', // amber-500
  },
  gcp: {
    text: 'text-blue-500',
    bg: 'bg-blue-500',
    darkText: 'dark:text-blue-400',
    darkBg: 'dark:bg-blue-400',
    badge: 'bg-blue-100 text-blue-700 dark:bg-blue-900/40 dark:text-blue-300',
    hex: '#3b82f6', // blue-500
  },
  azure: {
    text: 'text-sky-500',
    bg: 'bg-sky-500',
    darkText: 'dark:text-sky-400',
    darkBg: 'dark:bg-sky-400',
    badge: 'bg-sky-100 text-sky-700 dark:bg-sky-900/40 dark:text-sky-300',
    hex: '#0ea5e9', // sky-500
  },
  localstack: {
    text: 'text-teal-500',
    bg: 'bg-teal-500',
    darkText: 'dark:text-teal-400',
    darkBg: 'dark:bg-teal-400',
    badge: 'bg-teal-100 text-teal-700 dark:bg-teal-900/40 dark:text-teal-300',
    hex: '#14b8a6', // teal-500
  },
};

/** Neutral tokens for providers outside the known palette (never crashes). */
export const FALLBACK_PROVIDER_COLORS: ProviderColors = {
  text: 'text-slate-500',
  bg: 'bg-slate-500',
  darkText: 'dark:text-slate-400',
  darkBg: 'dark:bg-slate-400',
  badge: 'bg-slate-100 text-slate-700 dark:bg-slate-700 dark:text-slate-300',
  hex: '#64748b', // slate-500
};

/** Normalises free-form provider strings ('AWS', 'GCP ', 'LocalStack') to a key. */
export function normalizeProvider(provider?: string | null): KnownProvider | null {
  const key = (provider || '').trim().toLowerCase();
  if (key === 'aws' || key === 'amazon' || key === 'aws-bedrock') return 'aws';
  if (key === 'gcp' || key === 'google' || key === 'google-cloud') return 'gcp';
  if (key === 'azure' || key === 'azurerm' || key === 'microsoft-azure') return 'azure';
  if (key === 'localstack' || key === 'local') return 'localstack';
  return null;
}

export function providerColors(provider?: string | null): ProviderColors {
  const known = normalizeProvider(provider);
  return known ? PROVIDER_COLORS[known] : FALLBACK_PROVIDER_COLORS;
}

/**
 * The shared accessor: `providerColor('AWS')` ->
 * 'text-amber-500 bg-amber-500 dark:text-amber-400 dark:bg-amber-400'.
 * Unknown providers degrade to the neutral slate family.
 */
export function providerColor(provider?: string | null): string {
  const colors = providerColors(provider);
  return `${colors.text} ${colors.bg} ${colors.darkText} ${colors.darkBg}`;
}

/** Soft tinted chip classes for badges (recipe categories etc.). */
export function providerBadgeClass(provider?: string | null): string | null {
  const known = normalizeProvider(provider);
  return known ? PROVIDER_COLORS[known].badge : null;
}

/** Hex value for SVG attributes (pie slices, chart series). Null when unknown. */
export function providerHex(provider?: string | null): string | null {
  const known = normalizeProvider(provider);
  return known ? PROVIDER_COLORS[known].hex : null;
}
