// SPDX-License-Identifier: MPL-2.0
import React, { useState, useEffect, useRef } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Textarea from '../ui/Textarea';
import { Bot, Send, Loader2, MessageCircleQuestion } from 'lucide-react';

export interface ClarifyOption {
  label: string;
  value: string;
  description?: string;
  [key: string]: any;
}

export interface ConversationalClarifyAgentProps {
  questions: string[];
  options?: ClarifyOption[];
  onSubmit: (message: string, selectedOptionValue?: string) => void;
  onCancel: () => void;
  isLoading?: boolean;
}

type Message = {
  id: string;
  role: 'agent' | 'user';
  content: string;
  options?: ClarifyOption[];
};

/** Coerce a backend option (string or object) into value/label/description. */
const normalizeOption = (opt: ClarifyOption | string, index: number) => {
  const value =
    typeof opt === 'string'
      ? opt
      : String(opt.value || opt.id || opt.name || opt.label || opt.option || '');
  const label =
    typeof opt === 'string'
      ? opt
      : String(opt.label || opt.name || opt.title || opt.option || opt.value || '');
  const description = typeof opt === 'string' ? undefined : opt.description;
  return { value: value || String(index), label, description, index };
};

const ConversationalClarifyAgent: React.FC<ConversationalClarifyAgentProps> = ({
  questions,
  options = [],
  onSubmit,
  onCancel,
  isLoading = false,
}) => {
  const [chatHistory, setChatHistory] = useState<Message[]>([]);
  const [inputValue, setInputValue] = useState('');
  const scrollRef = useRef<HTMLDivElement>(null);

  // Auto-scroll to bottom
  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [chatHistory, inputValue]);

  // Initial load: add the newest question INSTANTLY (150ms fade-in). The old
  // typewriter locked the input for seconds — decoration must never block the
  // critical path, so questions render immediately and options stay live.
  useEffect(() => {
    if (questions.length > 0) {
      let latestQuestion = questions[questions.length - 1];

      // Strip out <think> blocks if any made it through to the frontend
      latestQuestion = latestQuestion.replace(/<think>[\s\S]*?<\/think>/g, '').trim();

      setChatHistory((prev) => {
        const isDuplicate = prev.length > 0 && prev[prev.length - 1].content === latestQuestion;
        if (!isDuplicate) {
          return [...prev, { id: `q-${Date.now()}`, role: 'agent', content: latestQuestion, options }];
        }
        return prev;
      });
    }
  }, [questions, options]);

  const lastAgentMessage = [...chatHistory].reverse().find((msg) => msg.role === 'agent');
  const normalizedOptions = (lastAgentMessage?.options ?? options).map(normalizeOption);
  const waitingForFirstQuestion = !lastAgentMessage;
  const agentRoundCount = chatHistory.filter((msg) => msg.role === 'agent').length;

  const handleSend = (text: string, optionValue?: string) => {
    if ((!text.trim() && !optionValue) || isLoading) return;

    setInputValue('');

    // Show the user's OWN words: resolve an option pick back to its label.
    let displayContent = text.trim();
    if (optionValue) {
      const picked = normalizedOptions.find((opt) => opt.value === optionValue);
      displayContent = picked?.label || optionValue;
    }

    setChatHistory((prev) => [
      ...prev,
      { id: `a-${Date.now()}`, role: 'user', content: displayContent },
    ]);

    // Submit single message to backend for conversational AI
    onSubmit(text, optionValue);
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSend(inputValue);
    }
  };

  // Digits 1–9 select the nth option while the input is empty and idle.
  useEffect(() => {
    const handleGlobalKey = (event: KeyboardEvent) => {
      if (isLoading || waitingForFirstQuestion) return;
      if (inputValue !== '') return;
      // Never hijack digits typed into ANOTHER control (editor, prompt bar…).
      const keyTarget = event.target as HTMLElement | null;
      if (keyTarget) {
        const tag = keyTarget.tagName;
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || keyTarget.isContentEditable) return;
      }
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const digit = Number(event.key);
      if (!Number.isInteger(digit) || digit < 1 || digit > 9) return;
      const target = normalizedOptions[digit - 1];
      if (!target || !target.label.trim()) return;
      handleSend('', target.value);
    };
    window.addEventListener('keydown', handleGlobalKey);
    return () => window.removeEventListener('keydown', handleGlobalKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isLoading, waitingForFirstQuestion, inputValue, normalizedOptions]);

  return (
    <motion.div
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: 'auto' }}
      exit={{ opacity: 0, height: 0 }}
      transition={{ type: 'spring', stiffness: 300, damping: 30 }}
      className="w-full overflow-hidden"
    >
      <Card
        className="w-full border-amber-200 dark:border-amber-900/50 bg-white dark:bg-slate-900 mb-6 rounded-[var(--radius-xl)] shadow-lg flex flex-col"
        aria-busy={isLoading}
      >
        {/* Header — framed around the user's task, not the agent */}
        <div className="flex items-center justify-between px-5 py-3.5 border-b border-amber-200/60 dark:border-amber-900/40 bg-amber-50/60 dark:bg-amber-950/20">
          <div className="flex items-center space-x-3">
            <div className="w-8 h-8 rounded-lg bg-amber-100 dark:bg-amber-900/40 flex items-center justify-center text-amber-700 dark:text-amber-400">
              <MessageCircleQuestion size={16} />
            </div>
            <div>
              <h3 className="text-sm font-bold text-slate-900 dark:text-slate-50">A few quick questions</h3>
              <p className="text-xs font-medium text-amber-700 dark:text-amber-400">
                Answer to refine your infrastructure plan
              </p>
            </div>
            {questions.length > 1 && (
              <span className="rounded-full bg-amber-100 dark:bg-amber-900/40 px-2 py-0.5 text-xs font-bold font-mono text-amber-700 dark:text-amber-400 tabular-nums">
                {Math.min(agentRoundCount + (lastAgentMessage ? 1 : 0), questions.length)} / {questions.length}
              </span>
            )}
          </div>
          {/* Honest labeling: this skips clarification — it does NOT cancel. */}
          <button
            type="button"
            onClick={onCancel}
            aria-label="Skip clarification questions and continue"
            className="h-8 px-3 rounded-lg text-xs font-semibold text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 transition-colors"
          >
            Skip questions
          </button>
        </div>

        {/* Chat Area */}
        <div ref={scrollRef} className="flex-1 p-6 space-y-6">
          <AnimatePresence initial={false}>
            {chatHistory.map((msg) => {
              const isLastAgentMsg = msg.role === 'agent' && msg === lastAgentMessage;
              // Dim everything but the present round — focus what needs action.
              const dimPastRound = msg.role === 'agent' && !isLastAgentMsg;
              return (
                <motion.div
                  key={msg.id}
                  initial={{ opacity: 0, y: 4 }}
                  animate={{ opacity: dimPastRound ? 0.6 : 1, y: 0 }}
                  transition={{ duration: 0.15, ease: 'easeOut' }}
                  className={`flex items-start space-x-3 ${msg.role === 'user' ? 'flex-row-reverse space-x-reverse' : ''}`}
                >
                  <div
                    className={`flex-shrink-0 w-7 h-7 rounded-lg flex items-center justify-center mt-1 ${
                      msg.role === 'agent'
                        ? 'bg-slate-100 dark:bg-slate-700 text-slate-500'
                        : 'bg-brand-primary text-white'
                    }`}
                  >
                    {msg.role === 'agent' ? <Bot size={14} /> : null}
                  </div>
                  <div className="max-w-[85%] flex flex-col gap-3">
                    <div
                      className={`px-4 py-3.5 text-sm leading-relaxed ${
                        msg.role === 'agent'
                          ? 'rounded-2xl rounded-tl-sm border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-800 dark:text-slate-200'
                          : 'bg-brand-primary text-white rounded-2xl rounded-tr-sm px-4 py-2.5 self-end'
                      }`}
                    >
                      <span className="whitespace-pre-wrap">{msg.content}</span>
                    </div>

                    {/* Numbered, keyboard-selectable options for the latest round */}
                    {isLastAgentMsg && !waitingForFirstQuestion && normalizedOptions.length > 0 && (
                      <motion.div
                        initial={{ opacity: 0, y: 4 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={{ duration: 0.15, ease: 'easeOut' }}
                        className="flex flex-col gap-2 mt-1"
                      >
                        {normalizedOptions.map((opt) => {
                          // Avoid rendering completely empty boxes or invalid objects
                          if (!opt.label || opt.label.trim() === '') return null;
                          return (
                            <motion.button
                              key={`opt-${opt.value}-${opt.index}`}
                              type="button"
                              whileHover={{ scale: 1.01 }}
                              whileTap={{ scale: 0.99 }}
                              onClick={() => handleSend('', opt.value)}
                              disabled={isLoading}
                              className="w-full flex items-start gap-3 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-4 py-3 text-left transition-colors hover:border-brand-primary-border hover:bg-orange-100/60 dark:hover:bg-orange-950/30 disabled:opacity-50 disabled:cursor-not-allowed"
                            >
                              <span className="shrink-0 w-5 h-5 rounded-md bg-slate-100 dark:bg-slate-700 text-xs font-bold font-mono text-slate-500 flex items-center justify-center mt-0.5">
                                {opt.index + 1}
                              </span>
                              <span className="flex-1">
                                <span className="block text-sm font-semibold text-slate-800 dark:text-slate-200">
                                  {opt.label}
                                </span>
                                {opt.description && (
                                  <span className="block text-xs font-normal text-slate-500 mt-0.5">
                                    {opt.description}
                                  </span>
                                )}
                              </span>
                            </motion.button>
                          );
                        })}
                        <p className="text-xs text-slate-400">Tip: press 1–3 to answer</p>
                      </motion.div>
                    )}
                  </div>
                </motion.div>
              );
            })}
          </AnimatePresence>

          {waitingForFirstQuestion && (
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              className="flex items-center space-x-2 text-slate-400 text-sm italic ml-10"
              role="status"
              aria-live="polite"
            >
              <Loader2 size={14} className="animate-spin" /> Thinking…
            </motion.div>
          )}
        </div>

        {/* Input Area */}
        <div className="p-4 border-t border-slate-100 dark:border-slate-800 bg-slate-50/50 dark:bg-slate-900/50">
          <div className="relative flex items-end gap-2 max-w-4xl mx-auto">
            <div className="flex-1 bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 focus-within:border-brand-primary focus-within:ring-1 focus-within:ring-brand-primary shadow-sm overflow-hidden transition-all">
              <Textarea
                id="clarify-input"
                label=""
                value={inputValue}
                onChange={(e) => setInputValue(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder={
                  waitingForFirstQuestion || isLoading ? 'Waiting for the agent…' : 'Type your answer…'
                }
                disabled={isLoading}
                className="w-full max-h-32 bg-transparent border-0 focus:ring-0 resize-none py-3 px-4 text-sm"
              />
            </div>
            {/* State lives on the action it affects: spinner inside the send button. */}
            <Button
              variant="primary"
              onClick={() => handleSend(inputValue)}
              disabled={!inputValue.trim() || isLoading}
              className="h-[46px] w-[46px] rounded-xl flex items-center justify-center p-0 flex-shrink-0"
              aria-label="Send Answer"
            >
              {isLoading ? (
                <Loader2 size={18} className="animate-spin text-white" />
              ) : (
                <Send size={18} className={inputValue.trim() ? 'text-white' : 'text-white/50'} />
              )}
            </Button>
          </div>
          <div className="text-center mt-2">
            <span className="text-xs text-slate-400">
              Enter to send · Shift+Enter for a new line · 1–9 to pick an option
            </span>
          </div>
        </div>
      </Card>
    </motion.div>
  );
};

export default ConversationalClarifyAgent;
