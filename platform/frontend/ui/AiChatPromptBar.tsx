// SPDX-License-Identifier: MPL-2.0
import React, { useRef, useEffect } from 'react';
import { Sparkles, ArrowRight, Loader2 } from 'lucide-react';

// Teaches the iterate affordance — clicking drops the example into the input.
const EXAMPLE_PROMPTS = [
  'Add a security group rule for port 443',
  'Change region to eu-west-1',
  'Add an S3 backend for state',
];

// AI Infra IDE v2 (approved mock) — promptBar slash commands. Optional: the
// bar renders identically to before when `slashCommands` is not supplied.
export interface SlashCommand {
  label: string;
  insert: string;
}

interface AiChatPromptBarProps {
  value: string;
  onChange: (val: string) => void;
  onSubmit: (prompt: string) => void;
  placeholder?: string;
  isDisabled?: boolean;
  isLoading?: boolean;
  /** IDE v2 promptBar slash chips (/fix /scan /plan /explain). */
  slashCommands?: SlashCommand[];
}

const AiChatPromptBar: React.FC<AiChatPromptBarProps> = ({
  value,
  onChange,
  onSubmit,
  placeholder = 'Ask AI to modify code... (e.g. "Add security group rule for port 443")',
  isDisabled = false,
  isLoading = false,
  slashCommands,
}) => {
  const inputRef = useRef<HTMLInputElement>(null);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (value.trim() && !isDisabled && !isLoading) {
      onSubmit(value);
    }
  };

  // Focus recovery when "Fix with AI" or similar is clicked (represented by value changes)
  useEffect(() => {
    if (value && inputRef.current) {
      inputRef.current.focus();
    }
  }, [value]);

  return (
    <div className="w-full max-w-4xl mx-auto px-4 py-2 select-none relative">
      {/* Example chips — only while the input is empty and actionable. */}
      {value === '' && !isDisabled && (
        <div className="flex flex-wrap justify-center gap-2 mb-2">
          {EXAMPLE_PROMPTS.map((example) => (
            <button
              key={example}
              type="button"
              onClick={() => onChange(example)}
              className="rounded-full border border-[#e2e8f0] dark:border-[#334155] bg-white dark:bg-[#1e293b] px-3 py-1 text-xs font-medium text-[#64748b] dark:text-[#94a3b8] hover:border-[#fdba74] hover:text-[#ea580c] transition-colors"
            >
              {example}
            </button>
          ))}
        </div>
      )}
      <form onSubmit={handleSubmit} className="relative group">
        {/* IDE v2 slash-command chips — inserted into the input on click. */}
        {slashCommands && slashCommands.length > 0 && (
          <div className="flex flex-wrap gap-1.5 mb-2" data-testid="prompt-bar-slash-chips">
            {slashCommands.map((cmd) => (
              <button
                key={cmd.label}
                type="button"
                onClick={() => onChange(cmd.insert)}
                className="px-2 py-0.5 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 font-mono text-[11px] text-slate-500 dark:text-slate-400 hover:border-orange-400 hover:text-orange-600 dark:hover:text-orange-400 transition-colors"
              >
                {cmd.label}
              </button>
            ))}
          </div>
        )}
        <div
          className={`flex items-center w-full bg-slate-50 dark:bg-slate-900/60 border border-slate-200 dark:border-slate-800 rounded-xl px-4 py-2.5 transition-all duration-200 relative z-10 ${
            isDisabled ? 'opacity-60 cursor-not-allowed' : 'hover:border-slate-300 dark:hover:border-slate-700'
          } focus-within:border-orange-500 focus-within:ring-2 focus-within:ring-orange-500/20`}
        >
          {/* Sparkles icon / loader — no decorative pulse loops. */}
          <div className="shrink-0 mr-3">
            {isLoading ? (
              <Loader2 size={16} className="text-[#f97316] animate-spin" />
            ) : (
              <Sparkles size={16} className="text-[#f97316]" />
            )}
          </div>

          {/* Text Input */}
          <input
            ref={inputRef}
            type="text"
            value={value}
            onChange={(e) => onChange(e.target.value)}
            disabled={isDisabled || isLoading}
            placeholder={placeholder}
            className="flex-1 bg-transparent border-none outline-none font-sans text-sm text-slate-800 dark:text-slate-200 placeholder:text-slate-500 dark:placeholder:text-slate-500 py-1.5 focus:ring-0 focus:outline-none"
          />

          {/* Submit Action */}
          <button
            type="submit"
            disabled={isDisabled || isLoading || !value.trim()}
            aria-label="Send prompt"
            data-testid="prompt-bar-submit"
            className={`shrink-0 flex items-center justify-center min-h-[44px] min-w-[44px] sm:min-h-0 sm:min-w-0 sm:h-8 sm:w-8 rounded-lg transition-all ${
              !value.trim() || isDisabled || isLoading
                ? 'bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 cursor-not-allowed'
                : 'bg-orange-500 hover:bg-orange-600 text-white active:scale-95 shadow-sm shadow-orange-500/10'
            }`}
          >
            <ArrowRight size={16} />
          </button>
        </div>
      </form>

    </div>
  );
};

export default AiChatPromptBar;
