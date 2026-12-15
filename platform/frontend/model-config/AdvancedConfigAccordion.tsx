// SPDX-License-Identifier: MPL-2.0
import React, { useId, useState } from 'react';
import { AdvancedConfig } from '../constants/models';

interface AdvancedConfigAccordionProps {
  values: AdvancedConfig;
  defaults: Partial<AdvancedConfig>;
  onChange: (v: AdvancedConfig) => void;
}

/** The five knobs that are really numbers (headers/metadata stay free-form JSON). */
type NumericField = 'max_tokens' | 'temperature' | 'timeout' | 'retry_attempts' | 'retry_delay';

/**
 * Limits used to ride along as `min`/`max`/`step` attributes on the inputs.
 * They live here now because the fields render as text (those attributes are
 * inert on type="text") and the very same bounds are enforced on blur.
 */
const NUMERIC_BOUNDS: Record<NumericField, { min: number; max?: number }> = {
  max_tokens: { min: 1 },
  temperature: { min: 0, max: 2 },
  timeout: { min: 1 },
  retry_attempts: { min: 0 },
  retry_delay: { min: 0 },
};

export const AdvancedConfigAccordion: React.FC<AdvancedConfigAccordionProps> = ({
  values,
  defaults,
  onChange,
}) => {
  const [isOpen, setIsOpen] = useState(false);
  const [headersStr, setHeadersStr] = useState(JSON.stringify(values.headers, null, 2));
  const [metadataStr, setMetadataStr] = useState(JSON.stringify(values.metadata, null, 2));

  // WHY text + string buffers: <input type="number"> hands the value to the
  // browser, which eats half-typed input - spinner arrows jump the field, a
  // cleared box ("-"/""/garbage) collapses to 0 upstream, and trailing dots
  // war with `step`. So each numeric field is a type="text" input carrying an
  // inputMode keyboard hint, backed by a LOCAL STRING BUFFER - the same trick
  // headersStr/metadataStr already play: the parent only learns about a number
  // once the buffer parses, and blur sanitises/clamps whatever is left.
  const [maxTokensStr, setMaxTokensStr] = useState(String(values.max_tokens));
  const [temperatureStr, setTemperatureStr] = useState(String(values.temperature));
  const [timeoutStr, setTimeoutStr] = useState(String(values.timeout));
  const [retryAttemptsStr, setRetryAttemptsStr] = useState(String(values.retry_attempts));
  const [retryDelayStr, setRetryDelayStr] = useState(String(values.retry_delay));

  const fieldUid = useId();

  const updateValue = <K extends keyof AdvancedConfig>(key: K, value: AdvancedConfig[K]) => {
    onChange({ ...values, [key]: value });
  };

  /** Shared text-input plumbing for one numeric field (commit-on-valid + sanitize-on-blur). */
  const numericField = (
    field: NumericField,
    buffer: string,
    setBuffer: (next: string) => void,
    parse: (raw: string) => number,
  ) => {
    const { min, max } = NUMERIC_BOUNDS[field];
    const clamp = (n: number) => Math.min(max ?? Number.POSITIVE_INFINITY, Math.max(min, n));

    return {
      value: buffer,
      onChange: (event: React.ChangeEvent<HTMLInputElement>) => {
        const raw = event.target.value;
        setBuffer(raw);
        const parsed = parse(raw.trim());
        // Don't update state while the buffer isn't a complete number, wait until valid
        // (clearing the box must NOT rewrite the saved value to 0).
        if (Number.isFinite(parsed)) updateValue(field, parsed);
      },
      onBlur: (event: React.FocusEvent<HTMLInputElement>) => {
        const current = values[field];
        // Same parser as onChange: Number('') would sneakily be 0, parseInt('')/-
        // parseFloat('abc') are NaN and mean "nothing sane typed yet".
        const parsed = parse(event.currentTarget.value.trim());
        const sanitized = Number.isFinite(parsed) ? clamp(parsed) : current;
        setBuffer(String(sanitized));
        // Restoring an unusable buffer is not a correction - only push real deltas up.
        if (sanitized !== current) updateValue(field, sanitized);
      },
    };
  };

  const handleHeadersChange = (str: string) => {
    setHeadersStr(str);
    try {
      const parsed = JSON.parse(str);
      updateValue('headers', parsed);
    } catch (e) {
      // Don't update state if invalid JSON, wait until valid
    }
  };

  const handleMetadataChange = (str: string) => {
    setMetadataStr(str);
    try {
      const parsed = JSON.parse(str);
      updateValue('metadata', parsed);
    } catch (e) {
      // Don't update state if invalid JSON, wait until valid
    }
  };

  const resetToDefaults = () => {
    const newValues = { ...values, ...defaults };
    onChange(newValues);
    if (defaults.headers) setHeadersStr(JSON.stringify(defaults.headers, null, 2));
    if (defaults.metadata) setMetadataStr(JSON.stringify(defaults.metadata, null, 2));
    if (typeof defaults.max_tokens === 'number') setMaxTokensStr(String(defaults.max_tokens));
    if (typeof defaults.temperature === 'number') setTemperatureStr(String(defaults.temperature));
    if (typeof defaults.timeout === 'number') setTimeoutStr(String(defaults.timeout));
    if (typeof defaults.retry_attempts === 'number') setRetryAttemptsStr(String(defaults.retry_attempts));
    if (typeof defaults.retry_delay === 'number') setRetryDelayStr(String(defaults.retry_delay));
  };

  const intParser = (raw: string) => parseInt(raw, 10);
  const decimalParser = (raw: string) => parseFloat(raw);

  return (
    <div className="border border-slate-200 dark:border-slate-700 rounded-md overflow-hidden bg-slate-50/50 dark:bg-slate-800/50">
      <button
        type="button"
        className="w-full px-4 py-3 flex items-center justify-between bg-slate-50 dark:bg-slate-800 hover:bg-slate-100 dark:hover:bg-slate-700/80 transition-colors focus:outline-none"
        onClick={() => setIsOpen(!isOpen)}
        aria-expanded={isOpen}
        aria-controls="advanced-config-panel"
      >
        <div className="flex items-center gap-2">
          <svg className={`w-4 h-4 text-slate-500 dark:text-slate-400 transition-transform ${isOpen ? 'rotate-90' : ''}`} fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" />
          </svg>
          <span className="font-medium text-sm text-slate-700 dark:text-slate-200">Advanced Settings</span>
        </div>
        {!isOpen && (
          <span className="text-xs text-slate-500 dark:text-slate-400">
            {values.max_tokens.toLocaleString()} tokens · {values.temperature} temp
          </span>
        )}
      </button>

      {isOpen && (
        <div id="advanced-config-panel" className="p-4 bg-white dark:bg-slate-800 border-t border-slate-200 dark:border-slate-700">
          <div className="flex justify-end mb-4">
            <button
              type="button"
              onClick={resetToDefaults}
              className="text-xs text-brand-primary hover:underline"
            >
              Reset to provider defaults
            </button>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4 mb-4">
            <div>
              <label htmlFor={`${fieldUid}-max-tokens`} className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">Max Tokens</label>
              <input
                id={`${fieldUid}-max-tokens`}
                type="text"
                inputMode="numeric"
                {...numericField('max_tokens', maxTokensStr, setMaxTokensStr, intParser)}
                className="w-full px-3 py-2 bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 rounded-md text-sm focus:ring-1 focus:ring-brand-primary focus:border-brand-primary"
              />
            </div>
            <div>
              <label htmlFor={`${fieldUid}-temperature`} className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">Temperature</label>
              <input
                id={`${fieldUid}-temperature`}
                type="text"
                inputMode="decimal"
                {...numericField('temperature', temperatureStr, setTemperatureStr, decimalParser)}
                className="w-full px-3 py-2 bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 rounded-md text-sm focus:ring-1 focus:ring-brand-primary focus:border-brand-primary"
              />
            </div>
            <div>
              <label htmlFor={`${fieldUid}-timeout`} className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">Timeout (sec)</label>
              <input
                id={`${fieldUid}-timeout`}
                type="text"
                inputMode="numeric"
                {...numericField('timeout', timeoutStr, setTimeoutStr, intParser)}
                className="w-full px-3 py-2 bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 rounded-md text-sm focus:ring-1 focus:ring-brand-primary focus:border-brand-primary"
              />
            </div>
            <div>
              <label htmlFor={`${fieldUid}-retry-attempts`} className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">Retry Attempts</label>
              <input
                id={`${fieldUid}-retry-attempts`}
                type="text"
                inputMode="numeric"
                {...numericField('retry_attempts', retryAttemptsStr, setRetryAttemptsStr, intParser)}
                className="w-full px-3 py-2 bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 rounded-md text-sm focus:ring-1 focus:ring-brand-primary focus:border-brand-primary"
              />
            </div>
            <div>
              <label htmlFor={`${fieldUid}-retry-delay`} className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">Retry Delay (sec)</label>
              <input
                id={`${fieldUid}-retry-delay`}
                type="text"
                inputMode="decimal"
                {...numericField('retry_delay', retryDelayStr, setRetryDelayStr, decimalParser)}
                className="w-full px-3 py-2 bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 rounded-md text-sm focus:ring-1 focus:ring-brand-primary focus:border-brand-primary"
              />
            </div>
          </div>

          <div className="space-y-4">
            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">Custom Headers (JSON)</label>
              <textarea
                value={headersStr}
                onChange={(e) => handleHeadersChange(e.target.value)}
                rows={3}
                className="w-full px-3 py-2 bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 rounded-md text-sm font-mono focus:ring-1 focus:ring-brand-primary focus:border-brand-primary"
                placeholder="{}"
              />
            </div>
            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">Metadata (JSON)</label>
              <textarea
                value={metadataStr}
                onChange={(e) => handleMetadataChange(e.target.value)}
                rows={3}
                className="w-full px-3 py-2 bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 rounded-md text-sm font-mono focus:ring-1 focus:ring-brand-primary focus:border-brand-primary"
                placeholder="{}"
              />
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
