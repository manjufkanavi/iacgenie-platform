// SPDX-License-Identifier: MPL-2.0
import React, { useRef, useEffect } from 'react';
import ContextPill from '../ui/ContextPill';
import { Cloud, Cpu, ArrowRight, Loader2 } from 'lucide-react';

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
  isCompact?: boolean;
}

// Recognition-over-recall starters — shown while the textarea is empty so a
// first-time user never faces delete-first friction or a blank-page anxiety.
const STARTER_PROMPTS = [
  'EKS cluster with Redis',
  'VPC with public/private subnets',
  'S3 static site with CloudFront',
];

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
  isCompact = false,
}) => {
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
      textareaRef.current.style.height = `${Math.min(Math.max(textareaRef.current.scrollHeight, 140), 280)}px`;
    }
  }, [prompt]);

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (prompt.trim() && !isLoading) {
        onSubmit();
      }
    }
  };

  if (isCompact) {
    // Running-state pill — same width as the entry card (no jump between
    // states) and keeps BOTH facts visible: provider AND model.
    return (
      <div className="w-full max-w-3xl mx-auto bg-white dark:bg-slate-900 rounded-full px-6 py-3 border border-slate-200 dark:border-slate-800 flex items-center justify-between gap-4">
        <div className="flex items-center gap-3 flex-1 min-w-0">
          <span className="w-2 h-2 rounded-full bg-brand-primary animate-pulse shrink-0" />
          <span className="text-[13px] text-slate-600 dark:text-slate-400 truncate">{prompt}</span>
        </div>
        <div className="flex gap-2 shrink-0">
          <span className="rounded-full bg-slate-100 dark:bg-slate-700 px-2.5 py-0.5 text-xs font-semibold text-slate-600 dark:text-slate-400">
            {provider}
          </span>
          <span className="rounded-full bg-slate-100 dark:bg-slate-700 px-2.5 py-0.5 text-xs font-semibold text-slate-600 dark:text-slate-400">
            {model}
          </span>
        </div>
      </div>
    );
  }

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
          className="w-full bg-transparent resize-none outline-none p-5 text-base leading-relaxed text-slate-900 dark:text-slate-100 placeholder:text-slate-500 dark:placeholder:text-slate-500 min-h-[140px] max-h-[280px]"
          disabled={isLoading}
        />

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
      {!prompt.trim() && (
        <div className="flex flex-wrap justify-center gap-2 mt-3">
          {STARTER_PROMPTS.map((starter) => (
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
