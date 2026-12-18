// SPDX-License-Identifier: MPL-2.0
/**
 * P5.1 — CmToolElectionHint: pure election predicate + presentational contract.
 *
 * Pins the legacy zero-diff guarantee at the predicate level: ONLY a composite
 * spec that declares a CM component AND a 'none'/absent project default yields
 * an election; flat/legacy specs and already-elected projects yield null.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import CmToolElectionHint, { electionNeeded } from '../pipeline/CmToolElectionHint';
import { parseSpecObject } from '../pipeline/compositeSpec';

const COMPOSITE_SPEC = parseSpecObject(
  JSON.stringify({
    components: [
      { id: 'infra', tool: 'opentofu', resources: ['aws_instance.web'] },
      { id: 'web-cm', tool: 'ansible' },
    ],
  })
);
const FLAT_SPEC = parseSpecObject(JSON.stringify({ provider: 'aws', resources: ['aws_instance.web'] }));

describe('electionNeeded (pure predicate)', () => {
  it('returns the declared tool for a composite spec with project default none', () => {
    expect(electionNeeded(COMPOSITE_SPEC, 'none')).toBe('ansible');
  });

  it('treats an absent/undefined project tool as none (fail-open election)', () => {
    expect(electionNeeded(COMPOSITE_SPEC, undefined)).toBe('ansible');
  });

  it('returns null when the project already elected a tool', () => {
    expect(electionNeeded(COMPOSITE_SPEC, 'ansible')).toBeNull();
    expect(electionNeeded(COMPOSITE_SPEC, 'puppet')).toBeNull();
  });

  it('returns null for flat/legacy specs even with no project default', () => {
    expect(electionNeeded(FLAT_SPEC, 'none')).toBeNull();
    expect(electionNeeded(FLAT_SPEC, undefined)).toBeNull();
  });

  it('tolerates junk and null specs without throwing', () => {
    expect(electionNeeded(null, 'none')).toBeNull();
    expect(electionNeeded(undefined, 'none')).toBeNull();
    expect(electionNeeded(parseSpecObject('not json'), 'none')).toBeNull();
    // Parsed object but no components[] at all.
    expect(electionNeeded({}, 'none')).toBeNull();
  });
});

describe('CmToolElectionHint rendering', () => {
  const baseProps = () => ({
    declaredTool: 'ansible' as const,
    canEdit: true,
    saving: false,
    onElect: vi.fn(),
    onOpenSettings: vi.fn(),
  });

  it('renders the heading and the declared-tool badge', () => {
    render(<CmToolElectionHint {...baseProps()} />);
    expect(screen.getByTestId('cm-election-hint')).toBeInTheDocument();
    expect(
      screen.getByText(/This request also needs configuration management/i)
    ).toBeInTheDocument();
    expect(screen.getByTestId('cm-election-hint-declared-badge')).toHaveTextContent('ansible');
  });

  it('clicking a tool button calls onElect with that tool', () => {
    const props = baseProps();
    render(<CmToolElectionHint {...props} />);
    fireEvent.click(screen.getByTestId('cm-election-hint-tool-ansible'));
    expect(props.onElect).toHaveBeenCalledWith('ansible');
    expect(props.onElect).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId('cm-election-hint-tool-puppet'));
    expect(props.onElect).toHaveBeenCalledWith('puppet');
  });

  it('disables pickers while saving and shows saving state', () => {
    render(<CmToolElectionHint {...baseProps()} saving={true} />);
    for (const tool of ['ansible', 'chef', 'puppet']) {
      expect(screen.getByTestId(`cm-election-hint-tool-${tool}`)).toBeDisabled();
    }
    expect(screen.getAllByText(/Saving…/).length).toBeGreaterThan(0);
  });

  it('read-only users see guidance and disabled pickers (never silence)', () => {
    render(<CmToolElectionHint {...baseProps()} canEdit={false} />);
    expect(screen.getByTestId('cm-election-hint')).toBeInTheDocument();
    expect(
      screen.getByTestId('cm-election-hint-readonly')
    ).toHaveTextContent(/ask a project owner/i);
    for (const tool of ['ansible', 'chef', 'puppet']) {
      expect(screen.getByTestId(`cm-election-hint-tool-${tool}`)).toBeDisabled();
    }
  });

  it('the settings link calls onOpenSettings', () => {
    const props = baseProps();
    render(<CmToolElectionHint {...props} />);
    fireEvent.click(screen.getByTestId('cm-election-hint-settings'));
    expect(props.onOpenSettings).toHaveBeenCalledTimes(1);
  });
});
