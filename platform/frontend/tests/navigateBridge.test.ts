// SPDX-License-Identifier: MPL-2.0
/**
 * P1.2 — SPA navigation bridge (lib/routerBridge.ts + store navigate()).
 *
 * Store-level spec following tests/projectAutoSelect.test.ts conventions:
 * no render, drive the real store action directly, reset module singletons
 * between tests via setState / the bridge setters (they are shared across
 * the file). jsdom's window.location is unforgeable, so the fallback is
 * observed through setFallbackNavigator() instead of stubbing location.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';

import { useAppStore } from '../store/useAppStore';
import { usePipelineStore } from '../store/usePipelineStore';
import {
  navigateInternal,
  setFallbackNavigator,
  setInternalNavigator,
} from '../lib/routerBridge';

afterEach(() => {
  // Module singletons are shared across the file — restore every seam.
  setInternalNavigator(null);
  setFallbackNavigator(null);
  useAppStore.setState({ currentView: 'landing' });
  usePipelineStore.setState({ activePipeline: null });
});

describe('P1.2 navigateInternal bridge', () => {
  it('(1) delegates to the registered navigator; falls back when none is registered', () => {
    const internal = vi.fn();
    const fallback = vi.fn();
    setInternalNavigator(internal);
    setFallbackNavigator(fallback);

    navigateInternal('/pipelines');
    expect(internal).toHaveBeenCalledWith('/pipelines');
    expect(fallback).not.toHaveBeenCalled();

    setInternalNavigator(null);
    navigateInternal('/settings');
    expect(fallback).toHaveBeenCalledWith('/settings');
  });
});

describe('P1.2 store navigate() routes through the bridge', () => {
  it('(2) with a registered bridge: pipeline-dashboard pushes /pipelines, never the fallback', () => {
    const internal = vi.fn();
    const fallback = vi.fn();
    setInternalNavigator(internal);
    setFallbackNavigator(fallback);

    useAppStore.getState().navigate('pipeline-dashboard');

    expect(internal).toHaveBeenCalledWith('/pipelines');
    expect(useAppStore.getState().currentView).toBe('pipeline-dashboard');
    expect(fallback).not.toHaveBeenCalled();
  });

  it('(3) with no navigator registered: settings falls back to /settings via the fallback seam', () => {
    const fallback = vi.fn();
    setFallbackNavigator(fallback);

    useAppStore.getState().navigate('settings');

    expect(fallback).toHaveBeenCalledWith('/settings');
    expect(useAppStore.getState().currentView).toBe('settings');
  });

  it('(4) resolves :id from usePipelineStore.activePipeline (seed -> id path, null -> /pipelines)', () => {
    const internal = vi.fn();
    const fallback = vi.fn();
    setInternalNavigator(internal);
    setFallbackNavigator(fallback);

    usePipelineStore.setState({
      activePipeline: {
        id: 'p-1',
        name: 'seeded run',
        phase: 'clarify',
        status: 'running',
        currentPhaseProgress: 0,
        startTime: new Date().toISOString(),
        elapsedSeconds: 0,
        retryCount: 0,
        errorCount: 0,
      },
    });
    useAppStore.getState().navigate('pipeline-detail');
    expect(internal).toHaveBeenCalledWith('/pipelines/p-1');

    usePipelineStore.setState({ activePipeline: null });
    useAppStore.getState().navigate('pipeline-detail');
    expect(internal).toHaveBeenLastCalledWith('/pipelines');
    expect(fallback).not.toHaveBeenCalled();
  });

  it('(5) same-path guard: landing maps to "/" which equals jsdom pathname — no navigation, view still set', () => {
    expect(window.location.pathname).toBe('/');
    const internal = vi.fn();
    const fallback = vi.fn();
    setInternalNavigator(internal);
    setFallbackNavigator(fallback);

    useAppStore.getState().navigate('landing');

    expect(internal).not.toHaveBeenCalled();
    expect(fallback).not.toHaveBeenCalled();
    expect(useAppStore.getState().currentView).toBe('landing');
  });
});
