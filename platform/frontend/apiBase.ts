// SPDX-License-Identifier: MPL-2.0
/**
 * Shared API base URL resolution for all browser-facing clients.
 *
 * Resolution order:
 *   1. Explicit `VITE_API_BASE_URL` (dev `.env` or build-time env) — kept for
 *      backwards compatibility with setups that run the backend on a
 *      dedicated host port.
 *   2. Same-origin (`window.location.origin`). The deployed stack fronts the
 *      backend with nginx (see platform/frontend/nginx.conf), which proxies
 *      `/api/` — including WebSocket upgrades — to the backend container, so
 *      the browser should talk same-origin. The historical fallback
 *      `http://localhost:8000` collides with the local Splash LLM server and
 *      breaks browser logins in the containerized dev stack.
 *
 * Trailing slashes are stripped so callers can concatenate paths safely.
 */
const explicitBase = import.meta.env.VITE_API_BASE_URL;
const originBase =
    typeof window !== 'undefined' && window.location
        ? window.location.origin
        : 'http://localhost:8000';

export const API_BASE: string = (explicitBase || originBase).replace(/\/+$/, '');

export default API_BASE;