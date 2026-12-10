// SPDX-License-Identifier: MPL-2.0
/**
 * PermissionDenied — the honest "you may not do this" state (F8.4, §U0.4).
 *
 * WHY IT EXISTS
 * -------------
 * Before this component a refused action ended in one of three lies: a button
 * that silently vanished (the user assumes the feature is missing), a spinner
 * that never resolves, or a toast repeating whatever the server said in
 * snake_case. None of them answer the only question the user actually has:
 * WHAT am I supposed to do about it?
 *
 * So this state says three things and nothing more:
 *   1. the action is not available to YOU (never "something went wrong");
 *   2. what would unlock it — the required role, in the platform's canonical
 *      vocabulary, phrased as a fact rather than a threat;
 *   3. who to ask, when the caller knows whom to ask.
 *
 * HONESTY RULES (§U0.4)
 * --------------------
 * - Never imply the action succeeded, queued or is "coming soon".
 * - Never invent a role requirement: `requiredRole` comes from the abilities
 *   payload (or the caller's own knowledge). Without it the copy stays generic
 *   instead of guessing "ask your admin".
 * - When the CLIENT could not reach the abilities endpoint, say so. A denial
 *   inferred from a stale role is not the same fact as a server refusal, and
 *   pretending otherwise trains users to distrust every message.
 * - Screen-reader friendly: rendered as a `status` region with a heading, so it
 *   is announced rather than skimmed past.
 */

import React from 'react';

import { ROLE_LABELS, normalizeRole, type Role } from '../../constants/roles';
import { cn } from '@/lib/utils';

export interface PermissionDeniedProps {
  /** Ability id the refusal is about, e.g. `project:delete`. Rendered verbatim. */
  action?: string;
  /** Canonical role that WOULD unlock it (`owner` | `admin` | `member` | `viewer`). */
  requiredRole?: Role | string | null;
  /** Heading override; defaults to a plain statement of the refusal. */
  title?: string;
  /** Extra sentence (support contact, ticket link text, project-specific note). */
  description?: string;
  /**
   * `denied`   — the server said no (default).
   * `unknown`  — the client could not ask; the refusal is inferred. Say so.
   */
  certainty?: 'denied' | 'unknown';
  /** Tighter padding for inline placements (toolbar rows, table cells). */
  compact?: boolean;
  className?: string;
}

const DEFAULT_TITLE = 'You do not have permission for this';

function requiredRolePhrase(requiredRole?: Role | string | null): string | null {
  if (!requiredRole) return null;
  const canonical = normalizeRole(requiredRole);
  const label = ROLE_LABELS[canonical];
  return label ? `${label} or higher` : null;
}

const PermissionDenied: React.FC<PermissionDeniedProps> = ({
  action,
  requiredRole,
  title,
  description,
  certainty = 'denied',
  compact = false,
  className,
}) => {
  const unlock = requiredRolePhrase(requiredRole);
  const headline = title ?? DEFAULT_TITLE;

  return (
    <div
      role="status"
      data-testid="permission-denied"
      data-certainty={certainty}
      data-action={action ?? undefined}
      className={cn(
        'rounded-lg border border-amber-300/70 bg-amber-50 text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200',
        compact ? 'px-3 py-2' : 'px-4 py-3',
        className,
      )}
    >
      <h3 className={cn('font-semibold', compact ? 'text-sm' : 'text-base')} data-testid="permission-denied-title">
        {headline}
      </h3>

      <p className={cn('mt-1 text-slate-700 dark:text-slate-300', compact ? 'text-xs' : 'text-sm')}>
        {certainty === 'unknown'
          ? 'We could not confirm your permissions right now, so this action is unavailable.'
          : 'This action is not available to your account.'}
        {unlock ? ` It requires ${unlock}.` : ''}
        {action ? (
          <>
            {' '}
            Restricted action: <code data-testid="permission-denied-action">{action}</code>.
          </>
        ) : null}
      </p>

      {description ? (
        <p className="mt-1 text-xs text-slate-600 dark:text-slate-400" data-testid="permission-denied-description">
          {description}
        </p>
      ) : null}
    </div>
  );
};

export default PermissionDenied;
export { PermissionDenied };
