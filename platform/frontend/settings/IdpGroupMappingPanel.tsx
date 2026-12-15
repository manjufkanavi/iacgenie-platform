// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useState } from 'react';
import { KeyRound, Plus, RefreshCw, Trash2 } from 'lucide-react';
import toast from 'react-hot-toast';

import Button from '../ui/Button';
import Card from '../ui/Card';
import Select from '../ui/Select';
import PermissionDenied from '../components/ui/PermissionDenied';
import { ROLES, ROLE_LABELS } from '../constants/roles';
import { useAbilities } from '../hooks/useAbilities';
import {
  idpMappingService,
  type IdpGroupMapping,
  type IdpMappingListing,
  type IdpMappingPreview,
} from '../services/idpMappingService';

/**
 * Settings ▸ SSO — IdP group → role mapping (EVOLUTION-PLAN §F8.7).
 *
 * THE ONE SENTENCE THIS SCREEN MUST NEVER LET YOU FORGET
 * ------------------------------------------------------
 * A row here is a SUGGESTION. It shapes the role a brand-new arrival is
 * GREETERD with; organisational membership and per-project overrides in the app
 * database remain the authorization source of truth and outrank it every time
 * (`services.permissions.resolve_effective_role`). Editing this table therefore
 * cannot promote anybody who is not already a member — the banner says so
 * plainly rather than implying the platform provisions people from Keycloak.
 *
 * WHAT IS EDITABLE HERE, AND WHY NOTHING MORE
 * -------------------------------------------
 * Group name → canonical role, plus an enable switch (park a rule without
 * losing it) and a free-text note for the next operator. Provisioning, SAML
 * attribute contracts and SCIM are deliberately absent: SCIM is Phase 5 and
 * realm surgery belongs in Keycloak, not in a dashboard.
 *
 * HONESTY RULES CARRIED OVER (§U0.4)
 * ----------------------------------
 * - The claim names the resolver ACTUALLY reads are displayed. "I added the
 *   group and nothing happened" is usually a claim-name mismatch, and the
 *   server publishes the answer instead of the user grepping logs.
 * - Loading, empty, error and permission states are all rendered; a failed
 *   load shows the server's sentence, never an empty table pretending to be
 *   "no mappings".
 * - Below the admin floor the editor is replaced by `PermissionDenied` naming
 *   the restricted action, rather than a form that 403s on submit.
 */

const MANAGE_ACTION = 'identity:mapping-manage';

interface DraftState {
  group: string;
  role: string;
  note: string;
}

const EMPTY_DRAFT: DraftState = { group: '', role: 'member', note: '' };

const IdpGroupMappingPanel: React.FC = () => {
  const abilities = useAbilities();
  const mayManage = abilities.can(MANAGE_ACTION);

  const [listing, setListing] = useState<IdpMappingListing | null>(null);
  const [draft, setDraft] = useState<DraftState>(EMPTY_DRAFT);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [preview, setPreview] = useState<IdpMappingPreview | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      setListing(await idpMappingService.list());
    } catch (error) {
      setListing(null);
      setLoadError(error instanceof Error ? error.message : String(error));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const saveDraft = async (event: React.FormEvent) => {
    event.preventDefault();
    const group = draft.group.trim();
    if (!group) {
      toast.error('Enter the IdP group name exactly as your realm spells it.');
      return;
    }
    setBusy(true);
    try {
      await idpMappingService.upsert({
        group,
        role: draft.role,
        note: draft.note.trim() || null,
      });
      toast.success(`Group "${group}" now suggests ${ROLE_LABELS[draft.role as 'member'] ?? draft.role}.`);
      setDraft(EMPTY_DRAFT);
      await load();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Could not save the mapping');
    } finally {
      setBusy(false);
    }
  };

  const toggleEnabled = async (row: IdpGroupMapping) => {
    setBusy(true);
    try {
      await idpMappingService.update(row.id, { enabled: !row.enabled });
      await load();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Could not update the mapping');
    } finally {
      setBusy(false);
    }
  };

  const removeRow = async (row: IdpGroupMapping) => {
    setBusy(true);
    try {
      await idpMappingService.remove(row.id);
      toast.success(`Removed the mapping for "${row.group}".`);
      await load();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Could not remove the mapping');
    } finally {
      setBusy(false);
    }
  };

  const showPreview = async () => {
    try {
      setPreview(await idpMappingService.previewMine());
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Could not read your groups');
    }
  };

  const rows = listing?.items ?? [];
  const claims = listing?.consulted_claims ?? [];

  return (
    <div className="space-y-6" data-testid="idp-group-mapping-panel">
      <Card data-testid="idp-mapping-truth-banner" className="border-brand-primary/30">
        <div className="flex items-start gap-3">
          <KeyRound className="mt-0.5 h-5 w-5 shrink-0 text-brand-primary" />
          <div className="text-sm text-slate-700 dark:text-slate-300 space-y-1">
            <p className="font-semibold text-slate-900 dark:text-slate-100">
              Suggestions only — the app database decides.
            </p>
            <p>
              A mapping tells the platform which role to <em>suggest</em> when somebody signs in
              from an identity-provider group. Organisation membership and per-project overrides
              always win, so no row here can grant access to somebody who is not already a member.
            </p>
            {listing && listing.mapping_enabled === false ? (
              <p className="text-amber-700 dark:text-amber-300" data-testid="idp-mapping-disabled-note">
                The mapping lookup is currently disabled (<code>IDP_GROUP_MAPPING_ENABLED=false</code>),
                so these rows are inert.
              </p>
            ) : null}
            {claims.length > 0 ? (
              <p className="text-xs text-slate-500 dark:text-slate-400" data-testid="idp-mapping-claims">
                Claims consulted:{' '}
                {claims.map((claim) => (
                  <code key={claim} className="mx-0.5 rounded bg-slate-100 px-1 py-0.5 dark:bg-slate-700">
                    {claim}
                  </code>
                ))}
                . If your realm emits another name, set{' '}
                <code>IDP_GROUP_CLAIMS</code> to it.
              </p>
            ) : null}
          </div>
        </div>
      </Card>

      {!mayManage ? (
        <PermissionDenied
          action={MANAGE_ACTION}
          requiredRole="admin"
          title="Editing IdP group mappings requires an administrator"
          description="Anyone may read the table; changing it is limited to admins and owners."
          certainty={abilities.source === 'unknown' ? 'unknown' : 'denied'}
        />
      ) : (
        <Card data-testid="idp-mapping-form-card">
          <form onSubmit={saveDraft} className="grid gap-4 md:grid-cols-3" aria-label="Add IdP group mapping">
            <div>
              <label htmlFor="idp-mapping-group" className="mb-1.5 block text-sm font-medium text-slate-700 dark:text-slate-300">
                IdP group
              </label>
              <input
                id="idp-mapping-group"
                data-testid="idp-mapping-group-input"
                value={draft.group}
                onChange={(event) => setDraft({ ...draft, group: event.target.value })}
                placeholder="platform-leads"
                disabled={busy}
                className="min-h-[44px] w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-50"
              />
            </div>
            <Select
              id="idp-mapping-role"
              label="Suggested role"
              value={draft.role}
              disabled={busy}
              onChange={(event) => setDraft({ ...draft, role: event.target.value })}
            >
              {ROLES.map((role) => (
                <option key={role.value} value={role.value}>
                  {role.label} — {role.blurb}
                </option>
              ))}
            </Select>
            <div>
              <label htmlFor="idp-mapping-note" className="mb-1.5 block text-sm font-medium text-slate-700 dark:text-slate-300">
                Note <span className="font-normal text-slate-500 dark:text-slate-400">(optional)</span>
              </label>
              <input
                id="idp-mapping-note"
                value={draft.note}
                onChange={(event) => setDraft({ ...draft, note: event.target.value })}
                placeholder="Why this group maps here"
                disabled={busy}
                className="min-h-[44px] w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-50"
              />
            </div>
            <div className="md:col-span-3">
              <Button type="submit" size="sm" isLoading={busy} data-testid="idp-mapping-save">
                <Plus className="mr-1 h-4 w-4" />
                Save mapping
              </Button>
            </div>
          </form>
        </Card>
      )}

      <Card data-testid="idp-mapping-list-card">
        <div className="mb-3 flex items-center justify-between">
          <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
            Configured mappings
          </h3>
          <div className="flex gap-2">
            <Button variant="secondary" size="sm" onClick={showPreview} data-testid="idp-mapping-preview-button">
              What my token says
            </Button>
            <Button variant="secondary" size="sm" onClick={() => void load()} data-testid="idp-mapping-refresh">
              <RefreshCw className="mr-1 h-4 w-4" />
              Reload
            </Button>
          </div>
        </div>

        {preview ? (
          <div
            className="mb-3 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300"
            data-testid="idp-mapping-preview"
          >
            Your groups:{' '}
            {preview.groups.length ? preview.groups.join(', ') : <em>none detected</em>} · Suggested role:{' '}
            <strong>{preview.suggested_role ?? 'none'}</strong>
            {preview.matched_group ? ` (matched "${preview.matched_group}")` : ''}
          </div>
        ) : null}

        {loading ? (
          <p className="text-sm text-slate-500 dark:text-slate-400" data-testid="idp-mapping-loading">Loading mappings…</p>
        ) : loadError ? (
          <p className="text-sm text-status-failed-text" data-testid="idp-mapping-error">{loadError}</p>
        ) : rows.length === 0 ? (
          <p className="text-sm text-slate-500 dark:text-slate-400" data-testid="idp-mapping-empty">
            No mappings configured. Everyone is greeted with the platform default role until you add one.
          </p>
        ) : (
          <ul className="divide-y divide-slate-200 dark:divide-slate-700">
            {rows.map((row) => (
              <li
                key={row.id}
                className="flex flex-wrap items-center justify-between gap-3 py-3"
                data-testid="idp-mapping-row"
              >
                <div className="min-w-0">
                  <p className="truncate text-sm font-medium text-slate-900 dark:text-slate-100">
                    {row.group}
                    <span className="ml-2 rounded bg-slate-100 px-2 py-0.5 text-xs font-semibold text-slate-700 dark:bg-slate-700 dark:text-slate-200">
                      suggests {ROLE_LABELS[row.role as 'member'] ?? row.role}
                    </span>
                    {row.enabled ? null : (
                      <span className="ml-2 text-xs text-amber-700 dark:text-amber-300">disabled</span>
                    )}
                  </p>
                  {row.note ? (
                    <p className="truncate text-xs text-slate-500 dark:text-slate-400">{row.note}</p>
                  ) : null}
                </div>
                {mayManage ? (
                  <div className="flex gap-2">
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={busy}
                      onClick={() => void toggleEnabled(row)}
                      data-testid={`idp-mapping-toggle-${row.id}`}
                    >
                      {row.enabled ? 'Disable' : 'Enable'}
                    </Button>
                    <Button
                      variant="danger"
                      size="sm"
                      disabled={busy}
                      onClick={() => void removeRow(row)}
                      data-testid={`idp-mapping-delete-${row.id}`}
                    >
                      <Trash2 className="mr-1 h-4 w-4" />
                      Remove
                    </Button>
                  </div>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </Card>
    </div>
  );
};

export default IdpGroupMappingPanel;
