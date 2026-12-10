// SPDX-License-Identifier: MPL-2.0
import React, { useEffect, useRef, useState } from 'react';
import { Copy, Trash2, Upload } from 'lucide-react';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Badge from '../ui/Badge';
import PageHeader from '../layout/PageHeader';
import Textarea from '../ui/Textarea';
import {
  licenseService,
  LicenseBindingRequest,
  LicenseState,
  LicenseStatus,
} from '../services/licenseService';
import toast from 'react-hot-toast';

/**
 * F9.4 — Licensing: the operator surface for offline, instance-bound grants.
 *
 * Three jobs, in the order an admin meets them:
 *   1. SAY WHERE WE STAND — the server's `state` plus its OWN warning sentence
 *      (`valid` / `expiring_soon` / `grace` / `expired` / `no_license`). Day
 *      counts come from the backend too; this page never recomputes expiry, so
 *      the countdown on screen is the countdown that will be enforced.
 *   2. HAND OVER THE BINDING — the instance id a vendor signs against, with a
 *      copy button. Reformatted or truncated it yields a grant this install
 *      rejects, so the value is relayed byte-for-byte.
 *   3. ACCEPT A GRANT — paste or pick the signed file. Failures render the
 *      backend's message verbatim (§U0.4): a bad signature, a foreign instance
 *      id and a missing issuer key are three different sentences and none of
 *      them gets softened into "something went wrong".
 *
 * Admin-only verbs are NOT gated by a client-side role guess — the API owns
 * that decision and a 403 is surfaced as-is.
 */

const STATE_BADGES: Record<LicenseState, { label: string; variant: 'success' | 'warning' | 'danger' | 'neutral' }> = {
  valid: { label: 'Licensed', variant: 'success' },
  expiring_soon: { label: 'Expiring soon', variant: 'warning' },
  grace: { label: 'Grace period', variant: 'warning' },
  expired: { label: 'Expired', variant: 'danger' },
  no_license: { label: 'Not activated', variant: 'neutral' },
};

const badgeFor = (state: string) => STATE_BADGES[state as LicenseState] ?? { label: state, variant: 'neutral' as const };

const formatDate = (iso: string | null): string => {
  if (!iso) return '—';
  const parsed = new Date(iso);
  return Number.isNaN(parsed.getTime()) ? iso : parsed.toLocaleDateString();
};

const LicensePage: React.FC = () => {
  const [status, setStatus] = useState<LicenseStatus | null>(null);
  const [binding, setBinding] = useState<LicenseBindingRequest | null>(null);
  const [bindingNote, setBindingNote] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [grantText, setGrantText] = useState('');
  const [isActivating, setIsActivating] = useState(false);
  const [activationMessage, setActivationMessage] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      setIsLoading(true);
      setError(null);
      try {
        setStatus(await licenseService.getStatus());
        if (cancelled) return;
        try {
          setBinding(await licenseService.getBindingRequest());
          setBindingNote(null);
        } catch (err) {
          // Binding metadata is admin-only; the instance id itself is on the
          // status payload, so a refusal narrows the panel instead of blanking it.
          setBinding(null);
          setBindingNote(err instanceof Error ? err.message : 'Binding details unavailable.');
        }
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Failed to load licensing status');
      } finally {
        if (!cancelled) setIsLoading(false);
      }
    };
    load();
    return () => {
      cancelled = true;
    };
  }, []);

  const handlePickFile = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    setGrantText(await file.text());
    setActivationMessage(null);
  };

  const handleActivate = async () => {
    const contents = grantText.trim();
    if (!contents) {
      setActivationMessage('Paste the signed license or choose a file first.');
      return;
    }
    setIsActivating(true);
    setActivationMessage(null);
    try {
      const result = await licenseService.activate(contents);
      setStatus(result.state);
      setActivationMessage(result.message);
      setGrantText('');
      if (fileInputRef.current) fileInputRef.current.value = '';
      toast.success(result.message);
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Activation failed';
      setActivationMessage(message);
      toast.error(message);
    } finally {
      setIsActivating(false);
    }
  };

  const handleDeactivate = async () => {
    if (!window.confirm('Remove the activated license? Writes stop as soon as the installation falls back to its license-free state.')) {
      return;
    }
    setIsActivating(true);
    try {
      const result = await licenseService.deactivate();
      setStatus(result.state);
      setActivationMessage(result.removed ? 'License removed.' : 'No license was stored.');
      toast.success(result.removed ? 'License removed' : 'Nothing to remove');
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Deactivation failed';
      setActivationMessage(message);
      toast.error(message);
    } finally {
      setIsActivating(false);
    }
  };

  const copyInstanceId = async () => {
    const value = binding?.instance_id || status?.instance_id;
    if (!value) return;
    try {
      await navigator.clipboard.writeText(value);
      toast.success('Instance ID copied');
    } catch {
      toast.error('Clipboard unavailable — select the ID manually');
    }
  };

  if (isLoading) {
    return (
      <div className="space-y-8">
        <PageHeader title="Licensing" subtitle="Reading the activation state..." />
        <div className="flex items-center justify-center py-16">
          <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-brand-primary"></div>
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="space-y-8">
        <PageHeader title="Licensing" subtitle="Unable to read the licensing state" />
        <Card className="p-6 border-red-200 bg-red-50">
          <h2 className="font-semibold text-red-800">Licensing status unavailable</h2>
          <p className="mt-1 text-sm text-red-700">{error}</p>
          <Button variant="secondary" size="sm" className="mt-4" onClick={() => window.location.reload()}>
            Retry
          </Button>
        </Card>
      </div>
    );
  }

  const badge = badgeFor(status?.state ?? 'no_license');
  const expiresIn = status?.days_until_expiry ?? null;
  const showCountdown =
    status?.licensed === true &&
    expiresIn !== null &&
    (status?.state === 'expiring_soon' || (status?.state === 'grace' && (status?.days_in_grace_left ?? 0) > 0));

  return (
    <div className="space-y-8">
      <PageHeader
        title="Licensing"
        subtitle="Signed grants verified locally against this installation. Nothing phones home."
        actions={<Badge variant={badge.variant}>{badge.label}</Badge>}
      />

      {status?.warning && (
        <Card
          className={
            status.state === 'expired'
              ? 'p-4 border-red-200 bg-red-50'
              : 'p-4 border-amber-200 bg-amber-50'
          }
        >
          <p className={status.state === 'expired' ? 'text-sm text-red-800' : 'text-sm text-amber-800'}>
            {status.warning}
          </p>
        </Card>
      )}

      {showCountdown && (
        <Card className="p-4">
          <p className="text-sm text-slate-700 dark:text-slate-300">
            {status?.state === 'grace'
              ? `${status?.days_in_grace_left} day(s) of grace remaining — ends ${formatDate(status?.grace_ends_at ?? null)}.`
              : `${expiresIn} day(s) until expiry (${formatDate(status?.expires_at ?? null)}).`}
          </p>
        </Card>
      )}

      <Card>
        <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Installation</h2>
        <dl className="mt-4 grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <dt className="text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">Customer</dt>
            <dd className="mt-1 text-sm text-slate-900 dark:text-slate-100">{status?.customer || '—'}</dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">Edition</dt>
            <dd className="mt-1 text-sm text-slate-900 dark:text-slate-100">{status?.edition || '—'}</dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">Issued</dt>
            <dd className="mt-1 text-sm text-slate-900 dark:text-slate-100">{formatDate(status?.issued_at ?? null)}</dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">Expires</dt>
            <dd className="mt-1 text-sm text-slate-900 dark:text-slate-100">{formatDate(status?.expires_at ?? null)}</dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">Features</dt>
            <dd className="mt-1 text-sm text-slate-900 dark:text-slate-100">
              {status?.features?.length ? status.features.join(', ') : '—'}
            </dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">Enforcement</dt>
            <dd className="mt-1 text-sm text-slate-900 dark:text-slate-100">
              {status?.enforcement_mode === 'enforce' ? 'Read-only until activated' : 'Warn-only'}
            </dd>
          </div>
        </dl>
      </Card>

      <Card>
        <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Binding request</h2>
        <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
          Send this to your vendor; the grant is signed against it.
        </p>
        <div className="mt-4 flex flex-col gap-3 sm:flex-row sm:items-center">
          <code className="flex-1 truncate rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-800 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200">
            {binding?.instance_id || status?.instance_id || '—'}
          </code>
          <Button variant="secondary" size="sm" onClick={copyInstanceId}>
            <Copy className="mr-2 h-4 w-4" />
            Copy
          </Button>
        </div>
        <dl className="mt-4 grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <dt className="text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">Algorithm</dt>
            <dd className="mt-1 text-sm text-slate-900 dark:text-slate-100">{binding?.algorithm || 'Ed25519'}</dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">Issuer key fingerprint</dt>
            <dd className="mt-1 break-all text-sm text-slate-900 dark:text-slate-100">
              {binding?.issuer_key_fingerprint || '—'}
            </dd>
          </div>
        </dl>
        {bindingNote && <p className="mt-3 text-xs text-slate-500 dark:text-slate-400">{bindingNote}</p>}
      </Card>

      <Card>
        <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-50">Activate a license</h2>
        {status?.activations_supported === false && (
          <p className="mt-1 text-sm text-amber-700 dark:text-amber-400">
            No issuer public key is configured on this installation, so an uploaded grant cannot be verified. Ask
            your operator to set LICENSE_PUBLIC_KEY.
          </p>
        )}
        <div className="mt-4 space-y-4">
          <input
            ref={fileInputRef}
            type="file"
            accept=".lic,.json,text/plain,application/json"
            onChange={handlePickFile}
            className="block w-full text-sm text-slate-600 dark:text-slate-300"
            aria-label="License file"
          />
          <Textarea
            id="license-grant"
            label="Signed license"
            rows={8}
            placeholder='Paste the contents of the license file, or pick it above.'
            value={grantText}
            onChange={(event) => setGrantText(event.target.value)}
            helperText="Verified offline against this installation's instance ID."
          />
          <div className="flex flex-wrap items-center gap-3">
            <Button variant="primary" isLoading={isActivating} onClick={handleActivate}>
              <Upload className="mr-2 h-4 w-4" />
              Activate
            </Button>
            {status?.licensed && (
              <Button variant="danger" size="sm" onClick={handleDeactivate} disabled={isActivating}>
                <Trash2 className="mr-2 h-4 w-4" />
                Remove license
              </Button>
            )}
          </div>
          {activationMessage && (
            <p className="text-sm text-slate-700 dark:text-slate-300">{activationMessage}</p>
          )}
        </div>
      </Card>
    </div>
  );
};

export default LicensePage;
