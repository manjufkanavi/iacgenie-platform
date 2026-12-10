// SPDX-License-Identifier: MPL-2.0
/**
 * "Custom (OpenAI-compatible)" provider rules — EVOLUTION-PLAN §5 U1.6.
 *
 * The provider registry (`constants/providers.ts`, mirrored from the backend
 * constants) ALREADY carries a `custom` entry; what was missing was the wizard
 * treating it as a first-class choice: nobody forced a real base URL, so users
 * happily saved the registry's placeholder endpoint. These helpers make the
 * custom path explicit and validated without touching the registry itself.
 */

/** Registry id of the OpenAI-compatible escape hatch. */
export const CUSTOM_PROVIDER_ID = 'custom';

/** How the option is advertised inside the wizard. */
export const CUSTOM_PROVIDER_OPTION_LABEL = 'Custom (OpenAI-compatible)';

/** Only these schemes can talk to an OpenAI-shaped endpoint. */
const ALLOWED_SCHEMES = ['http://', 'https://'];

/** True when the value begins with http:// or https:// (case-insensitive). */
export function isValidBaseUrl(value: unknown): boolean {
  if (typeof value !== 'string') return false;
  const trimmed = value.trim().toLowerCase();
  if (!trimmed) return false;
  return ALLOWED_SCHEMES.some((scheme) => trimmed.startsWith(scheme));
}

/**
 * Human-readable problem with a base URL, or null when it is acceptable.
 * An EMPTY value is reported separately so the custom-provider flow can insist
 * on an explicit endpoint instead of silently falling back to a placeholder.
 */
export function baseUrlErrorMessage(value: unknown): string | null {
  if (typeof value !== 'string' || value.trim() === '') {
    return 'Base URL is required for a custom endpoint.';
  }
  if (!isValidBaseUrl(value)) {
    return 'Base URL must start with http:// or https://';
  }
  return null;
}

/** Custom endpoints have no curated model catalogue — the name is typed freely. */
export function isCustomProvider(providerId: unknown): boolean {
  return String(providerId ?? '') === CUSTOM_PROVIDER_ID;
}
