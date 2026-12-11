// SPDX-License-Identifier: MPL-2.0
/**
 * P1.2 — bridge between the zustand store (non-React) and react-router.
 * App registers the router's navigate() inside <BrowserRouter> at boot;
 * everything else keeps calling store navigate(view). With no navigator
 * registered (unit tests, SSR, pre-boot) navigation falls back to a full
 * document load — the pre-P1.2 behavior.
 */
export type PathNavigator = (path: string) => void;

let internalNavigator: PathNavigator | null = null;
const documentFallback: PathNavigator = (path) => { window.location.href = path; };
let fallbackNavigator: PathNavigator = documentFallback;

export function setInternalNavigator(fn: PathNavigator | null): void {
  internalNavigator = fn;
}

/** Test seam: jsdom's window.location is unforgeable, so specs swap the
 *  fallback to observe it instead of stubbing location. Pass null to restore. */
export function setFallbackNavigator(fn: PathNavigator | null): void {
  fallbackNavigator = fn ?? documentFallback;
}

export function navigateInternal(path: string): void {
  (internalNavigator ?? fallbackNavigator)(path);
}
