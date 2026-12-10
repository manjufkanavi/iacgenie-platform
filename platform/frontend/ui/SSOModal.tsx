// SPDX-License-Identifier: MPL-2.0
import React, { useState } from 'react';
import Button from './Button';
import Modal from './Modal';

/**
 * Enterprise SSO prompt (EVOLUTION-PLAN §5 U1.10).
 * Rides the house `ui/Modal` — the hand-rolled full-screen wrapper and its
 * private close button are gone; ESC, backdrop click and focus return now
 * behave exactly like every other dialog in the product.
 */
interface SSOModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSubmit: (domain: string) => Promise<void> | void;
}

const SSOModal: React.FC<SSOModalProps> = ({ isOpen, onClose, onSubmit }) => {
  const [domain, setDomain] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);

    const trimmedDomain = domain.trim();
    if (!trimmedDomain) {
      setError('Please enter your organization domain or email');
      return;
    }

    setIsLoading(true);
    try {
      await onSubmit(trimmedDomain);
    } catch (err: any) {
      setError(err.message || 'SSO authentication failed');
    } finally {
      setIsLoading(false);
    }
  };

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title="Enterprise Single Sign-On"
      subtitle="Sign in using your corporate credentials"
      size="md"
      closeOnBackdrop={!isLoading}
      initialFocusSelector="#sso-domain"
      data-testid="sso-modal"
    >
      <form onSubmit={handleSubmit} className="space-y-4">
        <div>
          <label htmlFor="sso-domain" className="block text-xs font-bold text-gray-500 uppercase tracking-wider mb-2">
            Organization Domain or Email
          </label>
          <input
            id="sso-domain"
            type="text"
            value={domain}
            onChange={(e) => setDomain(e.target.value)}
            placeholder="e.g. acme.com or user@acme.com"
            disabled={isLoading}
            className="block w-full min-h-[44px] px-4 py-3 border border-gray-200 rounded-xl shadow-sm placeholder-gray-400 focus:outline-none focus:ring-4 focus:ring-brand-primary/10 focus:border-brand-primary transition-all duration-200"
            data-testid="sso-domain-input"
            required
          />
        </div>

        {error && (
          <div className="p-3 bg-red-50 border border-red-200 rounded-xl text-center" role="alert">
            <p className="text-xs font-semibold text-red-600">{error}</p>
          </div>
        )}

        <div className="flex flex-col gap-3 pt-2 sm:flex-row sm:space-x-3">
          <Button
            variant="secondary"
            size="md"
            onClick={onClose}
            className="flex-1 min-h-[44px]"
            disabled={isLoading}
          >
            Cancel
          </Button>
          <Button
            variant="primary"
            size="md"
            type="submit"
            className="flex-1 min-h-[44px]"
            disabled={isLoading || !domain.trim()}
            data-testid="sso-submit-button"
          >
            {isLoading ? (
              <div className="w-5 h-5 border-2 border-white border-t-transparent rounded-full animate-spin mx-auto" />
            ) : (
              'Proceed to SSO'
            )}
          </Button>
        </div>
      </form>
    </Modal>
  );
};

export default SSOModal;
