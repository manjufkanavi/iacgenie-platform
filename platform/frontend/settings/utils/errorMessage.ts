// SPDX-License-Identifier: MPL-2.0
/**
 * Shared error-message extraction for the settings surfaces.
 *
 * `toast.error(`...${error}`)` happily renders "[object Object]" when a service
 * throws something that is not an Error. Everything user-facing in settings/
 * funnels through here so a raw object can never surface as copy.
 */
export function errorMessage(error: unknown, fallback: string): string {
  if (typeof error === 'string' && error.trim()) return error;
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}
