// SPDX-License-Identifier: MPL-2.0
/**
 * Pre-flight gate for the generator submit path (EVOLUTION-PLAN §5 U1.2).
 *
 * Contract:
 *   request()  -> probe the provider ONCE (cached 60s)
 *      healthy            -> proceed immediately, no dialog
 *      unreachable        -> BLOCK with a dialog offering Retry / Continue anyway
 *   Continuing is always allowed (user agency) and is LOGGED, never hidden.
 */

import { useCallback, useState } from 'react';
import {
  invalidateHealthCache,
  probeModelHealth,
  type ModelHealthResult,
} from '../services/llmHealth';

export type PreflightDecision = 'proceeded' | 'continued-anyway' | 'cancelled' | 'blocked';

export interface UseGenerationPreflightOptions {
  /** Base URL of the configured provider (falls back to the documented default). */
  baseUrl?: string | null;
  /** Model id being asked for — included in probe copy. */
  model?: string | null;
  /** Invoked when generation may start (healthy probe, or explicit override). */
  onProceed: () => void;
  /** Observability hook for the "kept going anyway" choice. */
  onDecision?: (decision: PreflightDecision, result: ModelHealthResult | null) => void;
}

export interface GenerationPreflight {
  isChecking: boolean;
  isBlocked: boolean;
  blockedResult: ModelHealthResult | null;
  endpoint: string;
  request: () => Promise<void>;
  retry: () => Promise<void>;
  continueAnyway: () => void;
  cancel: () => void;
}

export function useGenerationPreflight(options: UseGenerationPreflightOptions): GenerationPreflight {
  const { baseUrl, model, onProceed, onDecision } = options;
  const [isChecking, setIsChecking] = useState(false);
  const [blockedResult, setBlockedResult] = useState<ModelHealthResult | null>(null);

  const endpoint = blockedResult?.url || '';

  const runProbe = useCallback(
    async (fresh: boolean) => {
      setIsChecking(true);
      if (fresh) invalidateHealthCache();
      try {
        const result = await probeModelHealth(baseUrl, model);
        if (result.ok) {
          setBlockedResult(null);
          onDecision?.('proceeded', result);
          onProceed();
          return;
        }
        setBlockedResult(result);
        onDecision?.('blocked', result);
      } finally {
        setIsChecking(false);
      }
    },
    [baseUrl, model, onProceed, onDecision]
  );

  const request = useCallback(() => runProbe(false), [runProbe]);

  const retry = useCallback(() => runProbe(true), [runProbe]);

  const continueAnyway = useCallback(() => {
    // Logged on purpose: an operator auditing "why did this run against a dead
    // provider?" deserves a trail, and the user deserves to know it was kept.
    console.info('[preflight] generation continued although the provider looked unreachable', {
      endpoint,
      detail: blockedResult?.detail ?? null,
    });
    setBlockedResult(null);
    onDecision?.('continued-anyway', blockedResult);
    onProceed();
  }, [blockedResult, endpoint, onProceed, onDecision]);

  const cancel = useCallback(() => {
    setBlockedResult(null);
    onDecision?.('cancelled', blockedResult);
  }, [blockedResult, onDecision]);

  return {
    isChecking,
    isBlocked: blockedResult !== null,
    blockedResult,
    endpoint: blockedResult?.url || '',
    request,
    retry,
    continueAnyway,
    cancel,
  };
}

export default useGenerationPreflight;
