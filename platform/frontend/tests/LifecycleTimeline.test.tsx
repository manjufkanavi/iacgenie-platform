// SPDX-License-Identifier: MPL-2.0
/**
 * T14 — LifecycleTimeline: day grouping, human/agent badges, honest states.
 * Pure-function mappers are tested alongside the render because the page
 * depends on their exact ordering/attribution decisions.
 */
import { describe, expect, it } from 'vitest';
import { render, screen, within } from '@testing-library/react';

import LifecycleTimeline, {
  auditItemsToEntries,
  eventMilestoneEntries,
  formatAuditDetail,
  mergeEventTimeline,
  type LifecycleTimelineEntry,
} from '../components/LifecycleTimeline';
import type { DriftEvent } from '../services/driftService';
import type { ProposalTimelineItem } from '../services/remediationService';

const AUDIT_ITEM = (over: Partial<ProposalTimelineItem> = {}): ProposalTimelineItem => ({
  id: 'a1',
  action: 'remediation.proposal.approved',
  actor_user_id: 'uid-owner',
  created_at: '2026-03-01T10:00:00+00:00',
  details: null,
  ...over,
});

const EVENT: DriftEvent = {
  id: 'evt-1',
  workspace_id: 'ws-1',
  project_id: 'p1',
  source: 'tofu',
  scan_id: null,
  resource_address: 'aws_instance.web',
  action: 'update',
  attribute_diff: null,
  severity: 'high',
  status: 'resolved',
  effective_status: 'resolved',
  detected_at: '2026-03-01T08:00:00+00:00',
  created_at: '2026-03-01T08:00:00+00:00',
  updated_at: '2026-03-02T09:00:00+00:00',
  acknowledged_by: 'uid-admin',
  acknowledged_at: '2026-03-01T09:00:00+00:00',
  snoozed_until: '2026-03-01T12:00:00+00:00',
  resolved_by: 'uid-owner',
  resolved_at: '2026-03-02T09:00:00+00:00',
  resolution_note: 'intentional tag change',
  advisory_only: false,
};

const ENTRY = (over: Partial<LifecycleTimelineEntry> & { timestamp: string }): LifecycleTimelineEntry => ({
  id: over.id ?? `e-${over.timestamp}`,
  label: over.label ?? 'Approved',
  actorKind: over.actorKind ?? 'human',
  ...over,
});

describe('LifecycleTimeline', () => {
  it('renders the honest empty line when there is no history', () => {
    render(<LifecycleTimeline entries={[]} />);
    expect(screen.getByTestId('timeline-empty')).toHaveTextContent('No recorded events yet');
    expect(screen.queryByTestId('timeline-entry')).not.toBeInTheDocument();
  });

  it('renders a loading line while the trail is being fetched', () => {
    render(<LifecycleTimeline entries={[ENTRY({ timestamp: '2026-03-01T10:00:00Z' })]} loading />);
    expect(screen.getByTestId('timeline-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('timeline-entry')).not.toBeInTheDocument();
  });

  it('renders an honest error line instead of a fabricated list', () => {
    render(<LifecycleTimeline entries={[]} error="backend exploded" />);
    expect(screen.getByTestId('timeline-error')).toHaveTextContent('backend exploded');
  });

  it('groups entries by calendar day with one header per day', () => {
    render(
      <LifecycleTimeline
        entries={[
          ENTRY({ id: 'a', timestamp: '2026-03-01T10:00:00Z', label: 'Detected' }),
          ENTRY({ id: 'b', timestamp: '2026-03-01T18:00:00Z', label: 'Approved' }),
          ENTRY({ id: 'c', timestamp: '2026-03-02T09:00:00Z', label: 'Applied', actorKind: 'agent' }),
        ]}
      />,
    );
    const days = screen.getAllByTestId('timeline-day');
    expect(days).toHaveLength(2);
    expect(within(days[0]).getByTestId('timeline-day-header')).toHaveTextContent('Mar 1, 2026');
    expect(within(days[0]).getAllByTestId('timeline-entry')).toHaveLength(2);
    expect(within(days[1]).getByTestId('timeline-day-header')).toHaveTextContent('Mar 2, 2026');
  });

  it('badges machine-driven actions and human decisions distinctly', () => {
    const entries = auditItemsToEntries([
      AUDIT_ITEM(),
      // The apply executor stamps approved_by (a HUMAN uid) onto machine work
      // (apply_executor.py:491) — the ACTION decides the badge, not the actor.
      AUDIT_ITEM({ id: 'a2', action: 'remediation.proposal.applied', actor_user_id: 'uid-owner' }),
    ]);
    render(<LifecycleTimeline entries={entries} />);
    const [first, second] = screen.getAllByTestId('timeline-entry');
    expect(within(first).getByText('Human')).toBeInTheDocument();
    expect(within(first).getByText('uid-owner')).toBeInTheDocument();
    expect(within(second).getByText('Agent')).toBeInTheDocument();
  });
});

describe('auditItemsToEntries', () => {
  it('maps the action vocabulary to labels, kinds and decoded details', () => {
    const entries = auditItemsToEntries([
      AUDIT_ITEM({ action: 'remediation.proposal.auto_approved', actor_user_id: 'autonomy-engine' }),
      AUDIT_ITEM({ id: 'a2', action: 'remediation.proposal.apply_failed', actor_user_id: 'uid-owner' }),
      AUDIT_ITEM({ id: 'a3', action: 'remediation.whitelist.entry_added', actor_user_id: 'uid-admin', details: { code: 'W1', message: 'added' } }),
      AUDIT_ITEM({ id: 'a4', details: 'plain string detail' }),
    ]);
    expect(entries.map((entry) => entry.label)).toEqual([
      'Auto-approved', 'Apply failed', 'remediation.whitelist.entry_added', 'Approved',
    ]);
    expect(entries.map((entry) => entry.actorKind)).toEqual(['agent', 'agent', 'human', 'human']);
    expect(entries[2].detail).toBe('code: W1 — message: added');
    expect(entries[3].detail).toBe('plain string detail');
  });

  it('drops rows without a timestamp and formats details honestly', () => {
    expect(auditItemsToEntries([AUDIT_ITEM({ created_at: null })])).toEqual([]);
    expect(formatAuditDetail(null)).toBeNull();
    expect(formatAuditDetail({})).toBeNull();
    expect(formatAuditDetail([1, 2])).toBeNull();
  });
});

describe('eventMilestoneEntries', () => {
  it('derives milestones from event columns in ascending order', () => {
    const entries = eventMilestoneEntries(EVENT);
    expect(entries.map((entry) => entry.label)).toEqual([
      'Detected', 'Recorded', 'Acknowledged', 'Snoozed', 'Resolved',
    ]);
    expect(entries[2].actor).toBe('uid-admin');
    expect(entries[3].detail).toContain('Until'); // snooze has NO actor column — never guessed
    expect(entries[3].actor).toBeNull();
    expect(entries[4].detail).toBe('intentional tag change');
    expect(entries[4].actor).toBe('uid-owner');
  });

  it('skips columns the event never reached', () => {
    const bare: DriftEvent = { ...EVENT, acknowledged_at: null, snoozed_until: null, resolved_at: null, resolution_note: null };
    expect(eventMilestoneEntries(bare).map((entry) => entry.label)).toEqual(['Detected', 'Recorded']);
  });
});

describe('mergeEventTimeline', () => {
  it('interleaves milestones and audit rows by timestamp', () => {
    const merged = mergeEventTimeline(
      { ...EVENT, acknowledged_at: null, snoozed_until: null, resolved_at: null },
      [AUDIT_ITEM({ created_at: '2026-03-01T07:00:00+00:00', action: 'remediation.proposal.classified', actor_user_id: 'classifier' })],
    );
    expect(merged.map((entry) => entry.label)).toEqual([
      'Classified', 'Detected', 'Recorded',
    ]);
  });
});
