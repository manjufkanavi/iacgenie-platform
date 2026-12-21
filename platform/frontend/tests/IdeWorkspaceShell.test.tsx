// SPDX-License-Identifier: MPL-2.0
/**
 * AI Infra IDE v2 shell tests — IdeTopBar / AiSidePanel / IdeWorkspaceShell.
 * Design reference: ~/.hermes/cache/scratch/iacgenie-monaco-ai-ide-v2.html
 * (header#topbar + aside#aiPanel were approved but never assembled into the
 * live generator; these components close that gap).
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import IdeTopBar from '../ui/IdeTopBar';
import AiSidePanel from '../ui/AiSidePanel';
import IdeWorkspaceShell from '../ui/IdeWorkspaceShell';

describe('IdeTopBar', () => {
  it('renders brand and session pill', () => {
    render(
      <IdeTopBar projectName="prod-webstack" jobId="8f3c21aa-1234" provider="AWS" cmTool="ansible" modelName="qwen4-35b" />,
    );
    expect(screen.getByTestId('ide-topbar')).toBeInTheDocument();
    expect(screen.getByText('GENERATOR')).toBeInTheDocument();
    expect(screen.getByText('prod-webstack')).toBeInTheDocument();
    // T10: connection state lives in the StatusBar only — no topbar indicator.
    expect(screen.queryByTestId('ide-ws-state')).toBeNull();
  });

  it('marks the active cloud and CM segment options with aria-pressed', () => {
    render(<IdeTopBar projectName="p" provider="GCP" cmTool="chef" />);
    expect(screen.getByTestId('ide-cloud-gcp')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('ide-cloud-aws')).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('ide-cm-chef')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('ide-cm-none')).toHaveAttribute('aria-pressed', 'false');
  });

  it('every control is live: cloud flip + CM settings navigation', async () => {
    const onProviderChange = vi.fn();
    const onOpenCmSettings = vi.fn();
    render(
      <IdeTopBar
        projectName="p"
        provider="AWS"
        cmTool="none"
        onProviderChange={onProviderChange}
        onOpenCmSettings={onOpenCmSettings}
      />,
    );
    await userEvent.click(screen.getByTestId('ide-cloud-gcp'));
    expect(onProviderChange).toHaveBeenCalledWith('GCP');
    await userEvent.click(screen.getByTestId('ide-cm-ansible'));
    expect(onOpenCmSettings).toHaveBeenCalled();
  });

  it('compact mode hides segments and model chip (narrow-column embeds)', () => {
    render(<IdeTopBar projectName="p" provider="AWS" cmTool="ansible" modelName="m" compact />);
    expect(screen.queryByTestId('ide-cloud-seg')).toBeNull();
    expect(screen.queryByTestId('ide-cm-seg')).toBeNull();
    expect(screen.queryByTestId('ide-model-chip')).toBeNull();
    expect(screen.getByTestId('ide-topbar')).toBeInTheDocument();
  });
});

describe('AiSidePanel', () => {
  it('renders CONTEXT-AWARE badge and ctx chips', () => {
    render(<AiSidePanel ctxChips={['main.tf', 'AWS']} onAsk={() => undefined} />);
    expect(screen.getByTestId('ai-side-panel')).toBeInTheDocument();
    expect(screen.getByText('CONTEXT-AWARE')).toBeInTheDocument();
    expect(screen.getByTestId('ai-ctx-chips')).toHaveTextContent('main.tf');
  });

  it('conversation rail shows an honest empty state', () => {
    render(<AiSidePanel onAsk={() => undefined} />);
    expect(screen.getByTestId('ai-conversation')).toHaveTextContent(/ask the ai to modify the stack/i);
  });

  it('Ask composer submits the draft and clears it', async () => {
    const onAsk = vi.fn();
    render(<AiSidePanel onAsk={onAsk} />);
    const input = screen.getByTestId('ai-ask-input');
    await userEvent.type(input, 'add an S3 bucket');
    await userEvent.click(screen.getByTestId('ai-ask-send'));
    expect(onAsk).toHaveBeenCalledWith('add an S3 bucket');
    expect(input).toHaveValue('');
  });

  it('Ask is disabled while a run is live', () => {
    render(<AiSidePanel onAsk={() => undefined} askDisabled />);
    expect(screen.getByTestId('ai-ask-send')).toBeDisabled();
  });
});

describe('IdeWorkspaceShell', () => {
  it('assembles topbar + center children + AI rail', () => {
    render(
      <IdeWorkspaceShell
        topBar={{ projectName: 'p', provider: 'AWS', cmTool: 'none' }}
        sidePanel={{ ctxChips: ['main.tf'], onAsk: () => undefined }}
      >
        <div data-testid="center-slot">editor</div>
      </IdeWorkspaceShell>,
    );
    expect(screen.getByTestId('ide-workspace-shell')).toBeInTheDocument();
    expect(screen.getByTestId('ide-topbar')).toBeInTheDocument();
    expect(screen.getByTestId('center-slot')).toBeInTheDocument();
    expect(screen.getByTestId('ai-side-panel')).toBeInTheDocument();
  });

  it('T11: collapses the AI rail to a 48px icon rail and expands again', async () => {
    render(
      <IdeWorkspaceShell
        topBar={{ projectName: 'p', provider: 'AWS', cmTool: 'none' }}
        sidePanel={{ ctxChips: [] }}
      >
        <div data-testid="center-slot">editor</div>
      </IdeWorkspaceShell>,
    );

    // Rail starts expanded — collapse chevron is present.
    expect(screen.getByTestId('ai-side-panel')).toBeInTheDocument();
    expect(screen.queryByTestId('ai-rail-collapsed')).toBeNull();
    const collapseBtn = screen.getByTitle('Collapse AI rail');
    await userEvent.click(collapseBtn);

    // Collapsed: icon rail with exactly 3 icon buttons (Sparkles/Inbox/Layers).
    const rail = screen.getByTestId('ai-rail-collapsed');
    expect(rail).toBeInTheDocument();
    expect(screen.queryByTestId('ai-side-panel')).toBeNull();
    expect(rail.querySelectorAll('button')).toHaveLength(3);

    // Expand via the Sparkles button → panel content returns.
    await userEvent.click(screen.getByTitle('Expand AI rail'));
    expect(screen.queryByTestId('ai-rail-collapsed')).toBeNull();
    expect(screen.getByTestId('ai-side-panel')).toBeInTheDocument();
  });

  it('omits the AI rail when sidePanel is not supplied (narrow embeds)', () => {
    render(
      <IdeWorkspaceShell topBar={{ projectName: 'p', compact: true }}>
        <div data-testid="center-slot">editor</div>
      </IdeWorkspaceShell>,
    );
    expect(screen.getByTestId('ide-topbar')).toBeInTheDocument();
    expect(screen.queryByTestId('ai-side-panel')).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// T1 (IDE Pro shell skeleton) — ADDITIVE cases only. Every pin above is the
// pre-T1 contract and must keep passing unmodified.
// ---------------------------------------------------------------------------
describe('IdeWorkspaceShell — T1 additive props', () => {
  it('renders no activity bar when the optional prop is absent (legacy path)', () => {
    render(
      <IdeWorkspaceShell topBar={{ projectName: 'p', compact: true }}>
        <div data-testid="center-slot">editor</div>
      </IdeWorkspaceShell>,
    );
    expect(screen.queryByTestId('activity-bar')).toBeNull();
    expect(screen.getByTestId('ide-workspace-shell')).toBeInTheDocument();
  });

  it('renders the activity bar leftmost and wires onSelect', async () => {
    const onSelect = vi.fn();
    render(
      <IdeWorkspaceShell
        topBar={{ projectName: 'p', compact: true }}
        activityBar={{
          items: [
            { id: 'explorer', icon: <span>E</span>, label: 'Explorer' },
            { id: 'search', icon: <span>S</span>, label: 'Search' },
          ],
          activeId: 'explorer',
          onSelect,
        }}
      >
        <div data-testid="center-slot">editor</div>
      </IdeWorkspaceShell>,
    );
    const bar = screen.getByTestId('activity-bar');
    expect(bar).toBeInTheDocument();
    expect(screen.getByTestId('activity-item-explorer')).toHaveAttribute('aria-pressed', 'true');
    await userEvent.click(screen.getByTestId('activity-item-search'));
    expect(onSelect).toHaveBeenCalledWith('search');
  });

  it('sidebarPanel replaces the legacy sidebar content (same host aside)', () => {
    render(
      <IdeWorkspaceShell
        topBar={{ projectName: 'p', compact: true }}
        sidebar={<div data-testid="legacy-sidebar-content">tree</div>}
        sidebarPanel={<div data-testid="new-sidebar-content">lanes</div>}
      >
        <div data-testid="center-slot">editor</div>
      </IdeWorkspaceShell>,
    );
    expect(screen.getByTestId('ide-sidebar')).toBeInTheDocument();
    expect(screen.getByTestId('new-sidebar-content')).toBeInTheDocument();
    expect(screen.queryByTestId('legacy-sidebar-content')).toBeNull();
  });

  it('legacy sidebar renders unchanged when sidebarPanel is absent', () => {
    render(
      <IdeWorkspaceShell
        topBar={{ projectName: 'p', compact: true }}
        sidebar={<div data-testid="legacy-sidebar-content">tree</div>}
      >
        <div data-testid="center-slot">editor</div>
      </IdeWorkspaceShell>,
    );
    expect(screen.getByTestId('ide-sidebar')).toBeInTheDocument();
    expect(screen.getByTestId('legacy-sidebar-content')).toBeInTheDocument();
  });

  it('bottomDock accepts rich {id,label} tabs and renders their labels', () => {
    render(
      <IdeWorkspaceShell
        topBar={{ projectName: 'p', compact: true }}
        bottomDock={{
          tabs: [
            { id: 'terminal', label: 'Terminal' },
            { id: 'problems', label: 'Problems' },
          ],
          activeTab: 0,
        }}
      >
        <div data-testid="center-slot">editor</div>
      </IdeWorkspaceShell>,
    );
    expect(screen.getByTestId('ide-bottom-dock')).toBeInTheDocument();
    expect(screen.getByText('Terminal')).toBeInTheDocument();
    expect(screen.getByText('Problems')).toBeInTheDocument();
  });

  it('bottomDock legacy string[] tabs keep rendering as before', () => {
    render(
      <IdeWorkspaceShell
        topBar={{ projectName: 'p', compact: true }}
        bottomDock={{ tabs: ['Output', 'Logs'], activeTab: 1 }}
      >
        <div data-testid="center-slot">editor</div>
      </IdeWorkspaceShell>,
    );
    expect(screen.getByText('Output')).toBeInTheDocument();
    expect(screen.getByText('Logs')).toBeInTheDocument();
  });
});
