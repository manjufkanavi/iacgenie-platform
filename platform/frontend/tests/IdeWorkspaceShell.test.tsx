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
import AiSidePanel, { IdeAuditLine } from '../ui/AiSidePanel';
import IdeWorkspaceShell from '../ui/IdeWorkspaceShell';

describe('IdeTopBar', () => {
  it('renders brand, session pill and connection state', () => {
    render(
      <IdeTopBar projectName="prod-webstack" jobId="8f3c21aa-1234" connected provider="AWS" cmTool="ansible" modelName="qwen4-35b" />,
    );
    expect(screen.getByTestId('ide-topbar')).toBeInTheDocument();
    expect(screen.getByText('GENERATOR')).toBeInTheDocument();
    expect(screen.getByText('prod-webstack')).toBeInTheDocument();
    expect(screen.getByTestId('ide-ws-state')).toHaveTextContent('connected');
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
  const audit: IdeAuditLine[] = [
    { ts: new Date().toISOString(), stage: 'plan', status: 'success', message: 'tofu plan ok' },
    { ts: new Date().toISOString(), stage: 'apply', status: 'error', message: 'boom' },
  ];

  it('renders CONTEXT-AWARE badge, ctx chips and the action trail', () => {
    render(<AiSidePanel ctxChips={['main.tf', 'AWS']} auditLines={audit} onAsk={() => undefined} />);
    expect(screen.getByTestId('ai-side-panel')).toBeInTheDocument();
    expect(screen.getByText('CONTEXT-AWARE')).toBeInTheDocument();
    expect(screen.getByTestId('ai-ctx-chips')).toHaveTextContent('main.tf');
    expect(screen.getByTestId('ai-action-trail')).toHaveTextContent('tofu plan ok');
    expect(screen.getByTestId('ai-action-trail')).toHaveTextContent('boom');
  });

  it('shows an honest empty state when there are no events', () => {
    render(<AiSidePanel onAsk={() => undefined} />);
    expect(screen.getByTestId('ai-action-trail')).toHaveTextContent(/no pipeline events yet/i);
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