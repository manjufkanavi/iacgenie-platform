// SPDX-License-Identifier: MPL-2.0
'use client';

import React, { useState } from 'react';
import { AlertTriangle } from 'lucide-react';
import Modal from './ui/Modal';

/**
 * Human-review interrupt (EVOLUTION-PLAN §5 U1.10).
 *
 * Was a hand-rolled full-screen overlay with its own invisible focus
 * behaviour. It now rides the house `ui/Modal`: Escape, backdrop click, Tab
 * cycling and focus-return-to-trigger come free, and the title is an <h2> that
 * nests under the page's single <h1>.
 */
interface InterruptOverlayProps {
  visible: boolean;
  reason: string | null;
  sessionId: string;
  onAction: (action: 'approve' | 'clarify' | 'escalate', comment: string) => Promise<void>;
  onClose: () => void;
}

export function InterruptOverlay({ visible, reason, sessionId, onAction, onClose }: InterruptOverlayProps) {
  const [comment, setComment] = useState('');
  const [loading, setLoading] = useState(false);
  const [action, setAction] = useState<'approve' | 'clarify' | 'escalate' | null>(null);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!action || !sessionId) return;
    setLoading(true);
    try {
      await onAction(action, comment);
      setAction(null);
      setComment('');
      onClose();
    } finally {
      setLoading(false);
    }
  };

  return (
    <Modal
      isOpen={visible}
      onClose={onClose}
      title="Human Review Required"
      subtitle={reason ?? undefined}
      icon={
        <div className="flex h-10 w-10 items-center justify-center rounded-full bg-yellow-500/20">
          <AlertTriangle className="h-5 w-5 text-yellow-500" aria-hidden="true" />
        </div>
      }
      size="lg"
      closeOnBackdrop={!loading}
      data-testid="interrupt-overlay"
    >
      <form onSubmit={handleSubmit} className="space-y-4">
        <textarea
          aria-label="Comment for the reviewer"
          className="w-full rounded-md border border-slate-300 bg-white p-3 text-sm text-slate-800 placeholder-slate-400 focus:border-brand-primary focus:outline-none dark:border-slate-600 dark:bg-slate-900 dark:text-slate-100"
          rows={3}
          placeholder="Add a comment (optional)..."
          value={comment}
          onChange={(e) => setComment(e.target.value)}
        />

        <div className="flex flex-col gap-3 sm:flex-row">
          {(['approve', 'clarify', 'escalate'] as const).map((choice) => (
            <button
              key={choice}
              type="button"
              onClick={() => { setAction(choice); }}
              aria-pressed={action === choice}
              className={`min-h-[44px] flex-1 rounded-md px-4 py-2 text-sm font-medium transition-colors ${
                action === choice
                  ? choice === 'approve'
                    ? 'bg-green-600 text-white'
                    : choice === 'clarify'
                      ? 'bg-blue-600 text-white'
                      : 'bg-red-600 text-white'
                  : choice === 'approve'
                    ? 'border border-green-600 text-green-600 hover:bg-green-600/10'
                    : choice === 'clarify'
                      ? 'border border-blue-600 text-blue-600 hover:bg-blue-600/10'
                      : 'border border-red-600 text-red-600 hover:bg-red-600/10'
              }`}
            >
              {choice === 'approve' ? 'Approve' : choice === 'clarify' ? 'Request Clarification' : 'Escalate'}
            </button>
          ))}
        </div>

        {action && (
          <div className="flex flex-col gap-3 sm:flex-row">
            <button
              type="submit"
              disabled={loading}
              className="min-h-[44px] flex-1 rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            >
              {loading ? 'Submitting...' : `Confirm ${action}`}
            </button>
            <button
              type="button"
              onClick={() => setAction(null)}
              className="min-h-[44px] flex-1 rounded-md border border-slate-300 px-4 py-2 text-sm font-medium text-slate-600 hover:bg-slate-100 dark:border-slate-600 dark:text-slate-300 dark:hover:bg-slate-700"
            >
              Cancel
            </button>
          </div>
        )}
      </form>
    </Modal>
  );
}

export default InterruptOverlay;
