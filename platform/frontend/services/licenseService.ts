// SPDX-License-Identifier: MPL-2.0
/**
 * Typed client for offline licensing (EVOLUTION-PLAN §F9.4).
 *
 * Contract consumed here (implemented server-side by `routers/license.py`):
 *   GET    /api/license/status           -> LicenseState (any authenticated user)
 *   GET    /api/license/binding-request  -> BindingRequest (ADMIN)
 *   POST   /api/license/activate         -> { message, state } (ADMIN)
 *   DELETE /api/license                  -> { removed, state } (ADMIN)
 *
 * FETCH IDIOM: `services/teamMemberService.ts` — plain `fetch` with
 * `getAuthHeaders()`, wrapped in `retryWithFreshToken()` so an expired access
 * token refreshes instead of dumping the admin onto the signin page mid-upload.
 *
 * HONESTY RULES CARRIED OVER (§U0.4)
 * ----------------------------------
 * - A non-2xx THROWS with the backend's authored `detail.message` when it sends
 *   one; the Licensing page renders that sentence instead of inventing a friendlier
 *   fiction. `NO_PUBLIC_KEY` / `CRYPTO_UNAVAILABLE` arrive as 503 and read exactly
 *   as badly as they are: activations are not configurable on this box yet.
 * - Nothing here guesses a state. The server owns `valid` / `expiring_soon` /
 *   `grace` / `expired` / `no_license` and the day counts; this client relays them.
 * - `instance_id` is relayed verbatim: it is the value a vendor signs against, so a
 *   cosmetically reformatted copy would produce a grant this install rejects.
 */
import { getAuthHeaders, retryWithFreshToken } from './authHeaders';

/** Server-side lifecycle states (`services/license_service.py`). */
export type LicenseState = 'valid' | 'expiring_soon' | 'grace' | 'expired' | 'no_license';

/** `GET /api/license/status` — mirrors `LicenseState.as_dict()` field for field. */
export interface LicenseStatus {
  state: LicenseState;
  licensed: boolean;
  instance_id: string;
  edition: string | null;
  customer: string | null;
  product: string | null;
  features: string[];
  issued_at: string | null;
  expires_at: string | null;
  grace_ends_at: string | null;
  /** Negative once past expiry; null while unlicensed. */
  days_until_expiry: number | null;
  days_in_grace_left: number | null;
  /** Human sentence the server composed — render it, do not paraphrase. */
  warning: string | null;
  error: string | null;
  /** 'enforce' when LICENSE_READ_ONLY_UNTIL_ACTIVATED is on, else 'warn-only'. */
  enforcement_mode: string;
  /** False when no issuer public key is configured — uploads cannot succeed. */
  activations_supported: boolean;
}

/** `GET /api/license/binding-request` — what a vendor needs to issue a grant. */
export interface LicenseBindingRequest {
  instance_id: string;
  algorithm: string;
  issuer_key_fingerprint: string | null;
  accepts_wildcard_instance: boolean;
}

/** `POST /api/license/activate` response envelope. */
export interface LicenseActivationResult {
  message: string;
  state: LicenseStatus;
}

/** `DELETE /api/license` response envelope. */
export interface LicenseDeactivationResult {
  removed: boolean;
  state: LicenseStatus;
}

const jsonHeaders = (): Record<string, string> => ({
  ...getAuthHeaders(),
  'Content-Type': 'application/json',
});

/** Surface the backend's authored message from a FastAPI error envelope. */
const failure = async (response: Response, verb: string): Promise<never> => {
  let detail = '';
  try {
    const body = await response.json();
    detail =
      body?.detail?.message ||
      body?.message ||
      (typeof body?.detail === 'string' ? body.detail : '');
  } catch {
    detail = '';
  }
  throw new Error(detail || `Failed to ${verb}: ${response.statusText}`);
};

const request = async <T>(url: string, init: RequestInit, verb: string): Promise<T> => {
  const response = await retryWithFreshToken(url, init, () => getAuthHeaders());
  if (!response.ok) await failure(response, verb);
  return (await response.json()) as T;
};

export const licenseService = {
  /** Current licensing state — safe for any authenticated user (banner input). */
  async getStatus(): Promise<LicenseStatus> {
    return request<LicenseStatus>('/api/license/status', { headers: getAuthHeaders() }, 'fetch license status');
  },

  /** Binding data a vendor signs against. ADMIN-only server-side (403 otherwise). */
  async getBindingRequest(): Promise<LicenseBindingRequest> {
    return request<LicenseBindingRequest>(
      '/api/license/binding-request',
      { headers: getAuthHeaders() },
      'fetch binding request',
    );
  },

  /** Offline activation: the FULL contents of the signed grant file. */
  async activate(fileContents: string): Promise<LicenseActivationResult> {
    return request<LicenseActivationResult>(
      '/api/license/activate',
      {
        method: 'POST',
        headers: jsonHeaders(),
        body: JSON.stringify({ license_text: fileContents }),
      },
      'activate license',
    );
  },

  /** Deactivation: drops the stored grant, reverting to the unlicensed state. */
  async deactivate(): Promise<LicenseDeactivationResult> {
    return request<LicenseDeactivationResult>(
      '/api/license',
      { method: 'DELETE', headers: getAuthHeaders() },
      'deactivate license',
    );
  },
};

export default licenseService;
