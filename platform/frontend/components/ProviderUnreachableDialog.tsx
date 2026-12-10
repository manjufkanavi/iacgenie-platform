// SPDX-License-Identifier: MPL-2.0
/**
 * Blocking-but-skippable provider warning shown before a generation starts
 * (EVOLUTION-PLAN §5 U1.2). The user keeps agency: "Continue anyway" always
 * works, and the choice is logged rather than silently swallowed.
 */

import React from 'react';
import { AlertTriangle } from 'lucide-react';
import Modal from '../ui/Modal';
import Button from '../ui/Button';

export interface ProviderUnreachableDialogProps {
  isOpen: boolean;
  /** Endpoint the probe tried (shown verbatim — no stack traces, ever). */
  endpoint: string;
  /** Human sentence describing the failure. */
  detail: string;
  onRetry: () => void;
  onContinueAnyway: () => void;
  onCancel: () => void;
  isRetrying?: boolean;
}

const ProviderUnreachableDialog: React.FC<ProviderUnreachableDialogProps> = ({
  isOpen,
  endpoint,
  detail,
  onRetry,
  onContinueAnyway,
  onCancel,
  isRetrying = false,
}) => {
  return (
    <Modal isOpen={isOpen} onClose={onCancel} title="Can’t reach your AI provider" size="md">
      <div data-testid="provider-unreachable-dialog" className="space-y-4">
        <p className="flex items-start gap-2 text-sm text-slate-700 dark:text-slate-300">
          <AlertTriangle className="h-4 w-4 mt-0.5 text-amber-500 flex-shrink-0" />
          <span>
            Can’t reach your AI provider at{' '}
            <span data-testid="provider-unreachable-endpoint" className="font-mono break-all">
              {endpoint}
            </span>{' '}
            — start the local model server or pick another model.
          </span>
        </p>

        <p data-testid="provider-unreachable-detail" className="text-xs text-slate-500 dark:text-slate-400 break-words">
          {detail}
        </p>

        <div className="flex flex-wrap items-center justify-end gap-2">
          <Button variant="ghost" size="sm" onClick={onCancel} data-testid="provider-unreachable-cancel">
            Not now
          </Button>
          <Button
            variant="secondary"
            size="sm"
            onClick={onRetry}
            isLoading={isRetrying}
            data-testid="provider-unreachable-retry"
          >
            {isRetrying ? 'Retrying…' : 'Retry'}
          </Button>
          <Button variant="primary" size="sm" onClick={onContinueAnyway} data-testid="provider-unreachable-continue">
            Continue anyway
          </Button>
        </div>
      </div>
    </Modal>
  );
};

export default ProviderUnreachableDialog;
