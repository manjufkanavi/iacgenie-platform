// SPDX-License-Identifier: MPL-2.0
import { localAuthService } from './localAuthService';

// Shared helper for all API services
export const getAuthHeaders = () => {
  const token = localAuthService.getAuthToken();
  if (!token) throw new Error("User not authenticated - No token found");
  return {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json"
  };
};

/**
 * Fetch wrapper that automatically refreshes the token on 401 and retries the request.
 * If refresh fails, clears auth and redirects to login.
 */
export async function retryWithFreshToken(
  url: string,
  options: RequestInit,
  getAuthHeadersFn?: () => Record<string, string>
): Promise<Response> {
  const response = await fetch(url, options);

  if (response.status === 401) {
    const refreshed = await localAuthService.refreshToken();
    if (refreshed) {
      const newHeaders = getAuthHeadersFn?.() || {
        Authorization: `Bearer ${localAuthService.getAuthToken()}`,
        "Content-Type": "application/json"
      };
      const retryOptions = { ...options, headers: newHeaders };
      return await fetch(url, retryOptions);
    }
    localAuthService.clearStorage();
    window.location.href = '/signin';
    throw new Error('Session expired. Please log in again.');
  }

  return response;
}

/**
 * Normalised failure for every `/api` call (F8.6).
 *
 * The backend answers refusals with ONE envelope (§8 reference-coded errors):
 * `{"detail": {"error": ..., "message": ..., "code": ...}}`. Relaying
 * `response.statusText` threw away the only useful half of that answer, so
 * screens fell back to inventing their own sentences ("Something went wrong")
 * — the opposite of §U0.4 honesty. This keeps the server's authored `message`
 * and its machine-readable `code` together on one throwable.
 */
export class ApiRequestError extends Error {
  readonly status: number;
  readonly code?: string;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = 'ApiRequestError';
    this.status = status;
    this.code = code;
  }
}

/** Turn a non-ok {@link Response} into an {@link ApiRequestError}. Never throws. */
export async function readApiError(response: Response, fallback: string): Promise<ApiRequestError> {
  let message = fallback;
  let code: string | undefined;
  // Clone when possible so a caller can still read the body; fall back to the
  // original stream when the runtime hands us a body-less double.
  let readable: Response = response;
  try {
    readable = response.clone();
  } catch {
    readable = response;
  }
  try {
    const body = (await readable.json()) as unknown;
    if (body && typeof body === 'object') {
      // FastAPI wraps refusals as {"detail": {...}}; older routes answer bare
      // objects, so both shapes are honoured. A TOP-LEVEL string is ignored on
      // purpose: that is usually an HTML error page, and piping markup into a
      // toast helps nobody.
      const detail = (body as { detail?: unknown }).detail;
      const source =
        detail && typeof detail === 'object'
          ? (detail as { message?: unknown; code?: unknown })
          : (body as { message?: unknown; code?: unknown });
      if (typeof source.message === 'string' && source.message.trim()) message = source.message;
      if (typeof source.code === 'string' && source.code.trim()) code = source.code;
      if (typeof detail === 'string' && detail.trim()) message = detail;
    }
  } catch {
    // Body was not JSON (proxy error page, truncated stream): keep the fallback.
  }
  return new ApiRequestError(message, response.status, code);
}
