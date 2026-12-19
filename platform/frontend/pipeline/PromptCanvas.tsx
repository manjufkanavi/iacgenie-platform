// SPDX-License-Identifier: MPL-2.0
import React, { useRef, useEffect, useState } from 'react';
import ContextPill from '../ui/ContextPill';
import { Cloud, Cpu, ArrowRight, Loader2 } from 'lucide-react';
import {
  matchSuggestions,
  fetchPromptSuggestions,
  fetchInstantSuggestions,
  mergeSuggestions,
  getFeaturedStarters,
  normalizeSuggestionLabel,
  sendSuggestionTelemetry,
  hashSuggestionLabel,
  clearShownTelemetryDedupe,
} from './promptSuggestions';
import type { PromptSuggestion } from './promptSuggestions';

interface PromptCanvasProps {
  prompt: string;
  setPrompt: (prompt: string) => void;
  model: string;
  setModel: (model: string) => void;
  provider: string;
  setProvider: (provider: string) => void;
  onSubmit: () => void;
  isLoading: boolean;
  modelOptions: { value: string; label: string }[];
  providerOptions: { value: string; label: string }[];
  /** Optional project context forwarded to the LLM suggestion endpoint. */
  projectId?: string;
  /** Optional model-config pin forwarded to the LLM suggestion endpoint. */
  modelConfigId?: string;
  /** Optional project CM-tool hint forwarded to the LLM suggestion endpoint (none|ansible|chef|puppet). */
  cmTool?: string;
}

/** Stable listbox identity for the aria-controls / aria-activedescendant wiring. */
const LISTBOX_ID = 'prompt-suggestions-listbox';

/** Trailing debounce before asking the LLM — local matches render instantly. */
const SUGGESTION_DEBOUNCE_MS = 400;

/** Trailing debounce before asking the zero-LLM Tier-1 instant endpoint (T8). */
const INSTANT_SUGGESTION_DEBOUNCE_MS = 100;

/** Merge pipeline for the Tier-1 instant lane (T8): drop stale 'instant'-tagged
 *  rows from `prev`, append `incoming` beneath everything else, dedupe by
 *  normalized label (FIRST occurrence wins — local variants beat server rows),
 *  hard cap at `limit`. */
function mergeInstantInto(
  prev: PromptSuggestion[],
  incoming: PromptSuggestion[],
  limit = 5
): PromptSuggestion[] {
  if (limit <= 0) return [];
  const rest = prev.filter((row) => row.source !== 'instant');
  const seen = new Set<string>();
  const merged: PromptSuggestion[] = [];
  for (const row of [...rest, ...incoming]) {
    const key = normalizeSuggestionLabel(row.label);
    if (!key || seen.has(key)) continue;
    seen.add(key);
    merged.push(row);
    if (merged.length >= limit) break;
  }
  return merged;
}

/** Telemetry tier for a rendered row: Tier-1 instant-lane rows are 'index',
 *  stamped LLM rows are 'llm', unstamped catalog rows are 'local'. */
function telemetryTierForRow(row: PromptSuggestion): 'local' | 'index' | 'llm' {
  if (row.source === 'instant') return 'index';
  if (row.source === 'llm') return 'llm';
  return 'local';
}

const PromptCanvas: React.FC<PromptCanvasProps> = ({
  prompt,
  setPrompt,
  model,
  setModel,
  provider,
  setProvider,
  onSubmit,
  isLoading,
  modelOptions,
  providerOptions,
  projectId,
  modelConfigId,
  cmTool = 'none',
}) => {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const [suggestions, setSuggestions] = useState<PromptSuggestion[]>([]);
  const [showDropdown, setShowDropdown] = useState(false);
  const [highlightedIndex, setHighlightedIndex] = useState(-1);
  const [isFetching, setIsFetching] = useState(false);
  // ReturnType<typeof setTimeout> — NodeJS.Timeout is NOT portable across
  // frontend tsconfigs (DOM vs @types/node lib collision).
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const abortControllerRef = useRef<AbortController | null>(null);
  const stalenessCounterRef = useRef(0);
  const lastQueryRef = useRef('');
  // Escape (or accepting a suggestion) suppresses reopen until the query moves.
  const dismissedQueryRef = useRef<string | null>(null);
  // Tier-1 instant lane (T8) — rows, debounce timer, abort controller, staleness.
  const instantRowsRef = useRef<PromptSuggestion[]>([]);
  const instantDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const instantAbortRef = useRef<AbortController | null>(null);
  const instantStalenessRef = useRef(0);

  // Recognition-over-recall starter chips — first 3 non-combo entries of the
  // selected provider from the shared catalog (single source of truth with
  // the matcher). Cheap 61-entry filter; no memo needed.
  const starterChips = getFeaturedStarters(provider);

  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
      textareaRef.current.style.height = `${Math.min(Math.max(textareaRef.current.scrollHeight, 140), 280)}px`;
    }
  }, [prompt]);

  // Hybrid suggestion engine: instant local matches + ungated debounced LLM
  // fetch merged on top (every query >= 2 chars schedules the LLM lane), with
  // a re-anchor fast path so typing through a visible suggestion never
  // flickers or refetches. Degrades silently — any fetch failure keeps local rows.
  useEffect(() => {
    const trimmed = prompt.trim();

    // Re-anchor: the user typed further characters that still prefix-match a
    // VISIBLE suggestion (label or template, case-insensitive). Keep the list
    // exactly as-is — no rebuild, no refetch, no abort, no highlight churn —
    // so typing through a suggestion never flickers. The existing cleanup of
    // the previous run already cleared any pending debounce timer; a fetch
    // already in flight is left to land (staleness untouched).
    const prevQuery = lastQueryRef.current;
    const isForwardExtension =
      trimmed.length > prevQuery.length && trimmed.startsWith(prevQuery);
    if (
      isForwardExtension &&
      trimmed.length >= 2 &&
      showDropdown &&
      suggestions.length > 0 &&
      trimmed !== dismissedQueryRef.current &&
      suggestions.some((row) => {
        const needle = trimmed.toLowerCase();
        return (
          row.label.toLowerCase().startsWith(needle) ||
          row.template.toLowerCase().startsWith(needle)
        );
      })
    ) {
      lastQueryRef.current = trimmed;
      return;
    }

    if (trimmed !== lastQueryRef.current) {
      lastQueryRef.current = trimmed;
      setHighlightedIndex(-1);
      if (debounceRef.current) {
        clearTimeout(debounceRef.current);
        debounceRef.current = null;
      }
      if (abortControllerRef.current) {
        abortControllerRef.current.abort();
        abortControllerRef.current = null;
      }
      // Invalidate any in-flight result from the previous query.
      stalenessCounterRef.current += 1;
      // Reset the Tier-1 instant lane too (T8): pending debounce dies, an
      // in-flight request aborts, and its rows must not ride into the new
      // query's list. (The re-anchor early-return path above is untouched —
      // its pending debounce dies via the effect cleanup, and an in-flight
      // instant fetch is left to land and merge into the kept list.)
      if (instantDebounceRef.current) {
        clearTimeout(instantDebounceRef.current);
        instantDebounceRef.current = null;
      }
      if (instantAbortRef.current) {
        instantAbortRef.current.abort();
        instantAbortRef.current = null;
      }
      instantStalenessRef.current += 1;
      instantRowsRef.current = [];
    }

    // Below the threshold — or the user dismissed this exact query — no dropdown.
    if (trimmed.length < 2 || trimmed === dismissedQueryRef.current) {
      setSuggestions([]);
      setIsFetching(false);
      setShowDropdown(false);
      instantRowsRef.current = [];
      return;
    }

    const localMatches = matchSuggestions(trimmed, 5, provider);
    setSuggestions(localMatches);
    setShowDropdown(localMatches.length > 0);

    // Tier-1 instant lane (T8): zero-LLM catalog rows slide in UNDER the local
    // rows ~100ms later. Same gate as above (>= 2 chars, not dismissed). Silent
    // on every failure mode; degraded='no_catalog' is treated as empty.
    instantDebounceRef.current = setTimeout(async () => {
      const instantStaleness = ++instantStalenessRef.current;
      const controller = new AbortController();
      instantAbortRef.current = controller;
      try {
        const result = await fetchInstantSuggestions(trimmed, {
          projectId,
          provider,
          cmTool,
          signal: controller.signal,
        });
        // Stale response check — a newer keystroke owns the UI now.
        if (instantStaleness !== instantStalenessRef.current) return;
        const rows = (result && !result.degraded ? result.suggestions : [])
          .map((row) => ({ ...row, source: 'instant' as const }));
        instantRowsRef.current = rows;
        if (rows.length > 0) {
          setSuggestions((prev) => mergeInstantInto(prev, rows));
          if (lastQueryRef.current !== dismissedQueryRef.current) {
            setShowDropdown(true);
          }
        }
      } catch {
        // Silent — Tier-1 failures are invisible to the user.
      }
    }, INSTANT_SUGGESTION_DEBOUNCE_MS);

    debounceRef.current = setTimeout(async () => {
      const currentStaleness = ++stalenessCounterRef.current;
      const controller = new AbortController();
      abortControllerRef.current = controller;
      setIsFetching(true);

      try {
        const result = await fetchPromptSuggestions(trimmed, {
          projectId,
          modelConfigId,
          provider,
          cmTool,
          signal: controller.signal,
        });

        // Stale response check — a newer keystroke owns the UI now.
        if (currentStaleness !== stalenessCounterRef.current) return;

        if (result && !result.degraded && result.suggestions.length > 0) {
          const merged = mergeSuggestions(
            result.suggestions.map((row) => ({ ...row, source: 'llm' as const })),
            [...matchSuggestions(trimmed, 5, provider), ...instantRowsRef.current],
            5
          );
          setSuggestions(merged);
          if (merged.length > 0 && lastQueryRef.current !== dismissedQueryRef.current) {
            setShowDropdown(true);
          }
        }
        // On null / degraded / empty: keep local matches only (silent fallback).
      } catch {
        // Silent — autocomplete degrades quietly; local rows remain.
      } finally {
        if (currentStaleness === stalenessCounterRef.current) {
          setIsFetching(false);
        }
      }
    }, SUGGESTION_DEBOUNCE_MS);

    return () => {
      if (debounceRef.current) {
        clearTimeout(debounceRef.current);
        debounceRef.current = null;
      }
      if (instantDebounceRef.current) {
        clearTimeout(instantDebounceRef.current);
        instantDebounceRef.current = null;
      }
    };
  }, [prompt, projectId, modelConfigId, provider, cmTool]);

  // Telemetry (T9): report impressions when rows render into the open dropdown.
  // 'shown' dedupes per (label_hash, tier) via the sender's module-level Set; the Set
  // clears whenever the dropdown closes (EVERY close path funnels through
  // showDropdown=false), so a reopen re-reports. Failures invisible.
  useEffect(() => {
    if (!showDropdown || suggestions.length === 0) {
      clearShownTelemetryDedupe();
      return;
    }
    for (const row of suggestions) {
      sendSuggestionTelemetry({
        event: 'shown',
        tier: telemetryTierForRow(row),
        category: row.category,
        provider,
        cm_tool: cmTool,
        label_hash: hashSuggestionLabel(row.label),
      });
    }
  }, [suggestions, showDropdown, provider, cmTool]);

  const acceptSuggestion = (suggestion: PromptSuggestion): void => {
    sendSuggestionTelemetry({
      event: 'accepted',
      tier: telemetryTierForRow(suggestion),
      category: suggestion.category,
      provider,
      cm_tool: cmTool,
      label_hash: hashSuggestionLabel(suggestion.label),
    });
    setPrompt(suggestion.template);
    // Suppress the dropdown for the accepted template until the user edits.
    dismissedQueryRef.current = suggestion.template;
    setShowDropdown(false);
    setHighlightedIndex(-1);
    textareaRef.current?.focus();
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    const dropdownOpen = showDropdown && suggestions.length > 0;

    if (!dropdownOpen) {
      // Original Enter-to-submit path (dropdown closed or empty).
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        if (prompt.trim() && !isLoading) {
          onSubmit();
        }
      }
      return;
    }

    switch (e.key) {
      case 'ArrowDown':
        e.preventDefault();
        setHighlightedIndex((prev) =>
          prev < suggestions.length - 1 ? prev + 1 : 0
        );
        break;

      case 'ArrowUp':
        e.preventDefault();
        setHighlightedIndex((prev) =>
          prev > 0 ? prev - 1 : suggestions.length - 1
        );
        break;

      case 'Enter':
        if (highlightedIndex >= 0 && highlightedIndex < suggestions.length) {
          e.preventDefault(); // Accept — do NOT submit.
          acceptSuggestion(suggestions[highlightedIndex]);
        } else if (!e.shiftKey) {
          // No highlight — fall through to the original submit behavior.
          e.preventDefault();
          if (prompt.trim() && !isLoading) {
            onSubmit();
          }
        }
        break;

      case 'Escape': {
        e.preventDefault();
        const dismissedRow =
          highlightedIndex >= 0 ? suggestions[highlightedIndex] : suggestions[0];
        sendSuggestionTelemetry({
          event: 'dismissed',
          tier: telemetryTierForRow(dismissedRow),
          category: dismissedRow.category,
          provider,
          cm_tool: cmTool,
          label_hash: hashSuggestionLabel(dismissedRow.label),
        });
        setShowDropdown(false);
        setHighlightedIndex(-1);
        // Suppress reopening until the query changes to a different value.
        dismissedQueryRef.current = prompt.trim();
        break;
      }

      case 'Tab':
        // Close without accepting.
        setShowDropdown(false);
        setHighlightedIndex(-1);
        break;
    }
  };

  return (
    <div className="w-full max-w-3xl mx-auto">
      <div className="relative w-full bg-white dark:bg-slate-900 rounded-2xl shadow-sm border border-slate-200 dark:border-slate-800 transition-all duration-200 focus-within:ring-2 ring-brand-primary ring-offset-2 dark:ring-offset-slate-950">
        <textarea
          ref={textareaRef}
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="e.g. Deploy a VPC with public and private subnets across two AZs…"
          aria-label="Infrastructure prompt"
          aria-autocomplete="list"
          aria-controls={showDropdown ? LISTBOX_ID : undefined}
          aria-activedescendant={
            highlightedIndex >= 0 ? `${LISTBOX_ID}-option-${highlightedIndex}` : undefined
          }
          className="w-full bg-transparent resize-none outline-none p-5 text-base leading-relaxed text-slate-900 dark:text-slate-100 placeholder:text-slate-500 dark:placeholder:text-slate-500 min-h-[140px] max-h-[280px]"
          disabled={isLoading}
        />

        {/* Hybrid suggestion dropdown — local matches instantly, LLM rows
            merged on top once they land. Inside the `relative` wrapper so
            `absolute w-full` hugs the textarea card. */}
        {showDropdown && suggestions.length > 0 && (
          <div
            id={LISTBOX_ID}
            role="listbox"
            aria-label="Prompt suggestions"
            className="absolute z-10 w-full mt-1 bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-lg shadow-lg max-h-64 overflow-y-auto"
          >
            {suggestions.map((suggestion, index) => (
              <button
                key={`${suggestion.label}-${index}`}
                type="button"
                role="option"
                aria-selected={index === highlightedIndex}
                id={`${LISTBOX_ID}-option-${index}`}
                onClick={() => acceptSuggestion(suggestion)}
                onMouseEnter={() => setHighlightedIndex(index)}
                className={`w-full text-left px-4 py-3 text-sm transition-colors ${
                  index === highlightedIndex
                    ? 'bg-brand-primary/10 text-brand-primary-hover'
                    : 'text-slate-700 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-700'
                }`}
              >
                <div className="font-medium">{suggestion.label}</div>
                <div className="text-xs text-slate-500 dark:text-slate-400 mt-1">
                  {suggestion.template}
                </div>
                <span className="inline-block mt-1 px-2 py-0.5 text-xs rounded bg-slate-100 dark:bg-slate-700 text-slate-600 dark:text-slate-400">
                  {suggestion.category}
                </span>
              </button>
            ))}

            {/* Shimmer row while the architect is thinking. */}
            {isFetching && (
              <div className="px-4 py-3 text-sm text-slate-500 dark:text-slate-400 animate-pulse">
                ⋯ asking the architect…
              </div>
            )}
          </div>
        )}

        <div className="border-t border-slate-100 dark:border-slate-700 bg-slate-50/60 dark:bg-slate-900/40 px-4 py-3 flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-4 rounded-b-2xl">
          <div className="flex flex-wrap items-center gap-2">
            <ContextPill
              label="Provider"
              icon={Cloud}
              options={providerOptions}
              value={provider}
              onChange={setProvider}
              disabled={isLoading}
            />
            <ContextPill
              label="Model"
              icon={Cpu}
              options={modelOptions}
              value={model}
              onChange={setModel}
              disabled={isLoading}
            />
          </div>

          <div className="flex items-center justify-end gap-3">
            <span className="hidden md:inline text-xs text-slate-400">
              Enter to generate · Shift+Enter for a new line
            </span>
            {/* Labeled primary action. The 44px-floor class fragments are
                pinned by tests/MobileTargets.test.tsx — keep them verbatim. */}
            <button
              type="button"
              onClick={onSubmit}
              disabled={isLoading || !prompt.trim()}
              aria-label="Generate"
              data-testid="generator-submit-button"
              className={`inline-flex items-center justify-center gap-2 h-10 px-4 rounded-lg text-sm font-semibold shadow-sm transition-colors min-h-[44px] min-w-[44px] sm:min-h-0 sm:min-w-0
                ${isLoading || !prompt.trim()
                  ? 'bg-slate-100 dark:bg-slate-800 text-slate-400 cursor-not-allowed'
                  : 'bg-brand-primary hover:bg-brand-primary-hover text-white'
                }`}
            >
              {isLoading ? (
                <>
                  <Loader2 size={16} className="animate-spin" />
                  Generating…
                </>
              ) : (
                <>
                  Generate
                  <ArrowRight size={16} />
                </>
              )}
            </button>
          </div>
        </div>
      </div>

      {/* Starter chips — only while the surface is empty. */}
      {!prompt.trim() && starterChips.length > 0 && (
        <div className="flex flex-wrap justify-center gap-2 mt-3">
          {starterChips.map((starter) => (
            <button
              key={starter}
              type="button"
              onClick={() => {
                setPrompt(starter);
                textareaRef.current?.focus();
              }}
              className="rounded-full border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-600 dark:text-slate-400 hover:border-brand-primary-border hover:text-brand-primary-hover transition-colors"
            >
              {starter}
            </button>
          ))}
        </div>
      )}
    </div>
  );
};

export default PromptCanvas;
