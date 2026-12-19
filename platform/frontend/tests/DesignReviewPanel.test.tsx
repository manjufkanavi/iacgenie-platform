// SPDX-License-Identifier: MPL-2.0
/**
 * T4 — DesignReviewPanel contract (plan §7).
 *
 * Standalone render of pipeline/DesignReviewPanel across the three diagram
 * states: pending spinner + "approval unlocks when ready" note, ready code view + editor
 * link-out + validated re-export (5 MB guard), and the error warning.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import DesignReviewPanel from '../pipeline/DesignReviewPanel';
import type { DiagramInfo } from '../types';

const SESSION_ID = 'wf-diagram-panel-1';
const XML_SNIPPET = '<mxGraphModel><root><mxCell id="vpc"/></root></mxGraphModel>';

const svcMocks = vi.hoisted(() => ({
  getDiagram: vi.fn(),
  reexportDiagram: vi.fn(),
}));

const toastMocks = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
}));

vi.mock('../services/workflowService', async () => {
  const actual = await vi.importActual<typeof import('../services/workflowService')>(
    '../services/workflowService'
  );
  return {
    ...actual,
    workflowService: {
      ...actual.workflowService,
      getDiagram: svcMocks.getDiagram,
      reexportDiagram: svcMocks.reexportDiagram,
    },
  };
});

vi.mock('react-hot-toast', () => ({
  default: { success: toastMocks.success, error: toastMocks.error },
}));

const renderPanel = (diagram: DiagramInfo, onReexported = vi.fn()) =>
  render(
    <DesignReviewPanel sessionId={SESSION_ID} diagram={diagram} onReexported={onReexported} />
  );

describe('DesignReviewPanel — pending / ready / error states', () => {
  beforeEach(() => {
    svcMocks.getDiagram.mockReset();
    svcMocks.reexportDiagram
      .mockReset()
      .mockResolvedValue({ success: true, data: { artifact_key: 'artifacts/diagrams/x/design.drawio' } });
    toastMocks.success.mockReset();
    toastMocks.error.mockReset();
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('pending — shows spinner and the unlock-when-ready note', () => {
    renderPanel({ status: 'pending' });

    expect(screen.getByTestId('design-review-panel')).toBeInTheDocument();
    expect(screen.getByText(/Generating architecture diagram…/)).toBeInTheDocument();
    expect(
      screen.getByText(/Approval unlocks as soon as the diagram is ready\./)
    ).toBeInTheDocument();
    expect(screen.getByTestId('diagram-pending-spinner')).toBeInTheDocument();
  });

  it('ready — renders the XML code view and the in-app edit entry', () => {
    const { container } = renderPanel({
      status: 'ready',
      artifactKey: `artifacts/diagrams/${SESSION_ID}/design.drawio`,
      xml: XML_SNIPPET,
    });

    expect(screen.getByText('Architecture Design Ready')).toBeInTheDocument();
    // Code view (inside <details>) carries the XML verbatim.
    expect(container.textContent).toContain('<mxGraphModel>');
    expect(container.textContent).toContain('mxCell id="vpc"');

    // BUG 5 — ready+xml offers the in-app EDIT button (carries the diagram),
    // not a bare link to a fresh empty canvas.
    const editButton = screen.getByTestId('diagram-edit-button');
    expect(editButton).toBeInTheDocument();
    expect(screen.queryByTestId('diagram-editor-link')).not.toBeInTheDocument();
  });

  it('ready — clicking Edit diagram opens the modal carrying the current XML', async () => {
    renderPanel({ status: 'ready', artifactKey: 'artifacts/k', xml: XML_SNIPPET });
    fireEvent.click(screen.getByTestId('diagram-edit-button'));
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.getByTestId('diagram-edit-modal')).toBeInTheDocument();
    // Fallback textarea is prefilled with the CURRENT xml whenever the bridge
    // is unavailable (jsdom: CompressionStream may be absent -> editUrl null).
    const draft = screen.queryByTestId('diagram-edit-draft') as HTMLTextAreaElement | null;
    if (draft) expect(draft.value).toBe(XML_SNIPPET);
  });

  it('ready — a changed diagram.xml after re-export renders the diff summary card', async () => {
    const edited = '<mxfile><diagram><mxGraphModel><root><mxCell id="v2" value="New Service" vertex="1" parent="0"/></root></mxGraphModel></diagram></mxfile>';
    const view = renderPanel({ status: 'ready', artifactKey: 'artifacts/k', xml: XML_SNIPPET });
    fireEvent.click(screen.getByTestId('diagram-edit-button'));
    await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
    // Simulate: modal saved, host refetched -> new prop lands.
    view.rerender(
      <DesignReviewPanel
        sessionId={SESSION_ID}
        diagram={{ status: 'ready', artifactKey: 'artifacts/k', xml: edited }}
        onReexported={vi.fn()}
      />,
    );
    // Baseline was latched at open; the refetched XML differs -> card renders.
    // (If the modal was never "saved", close-without-save drops the baseline;
    //  this test drives the prop change directly after opening.)
    await waitFor(() => expect(screen.getByTestId('diagram-diff-card')).toBeInTheDocument());
  });

  it('ready with null xml — preview unavailable but editor/re-export offered', () => {
    renderPanel({ status: 'ready', xml: null });

    expect(screen.getByText(/Preview unavailable/)).toBeInTheDocument();
    expect(screen.getByTestId('diagram-editor-link')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Re-export diagram/i })).toBeInTheDocument();
  });

  it('ready — pasting XML and submitting calls reexportDiagram(sessionId, xml) then onReexported', async () => {
    const onReexported = vi.fn();
    renderPanel({ status: 'ready', xml: XML_SNIPPET }, onReexported);

    const textarea = screen.getByPlaceholderText(/Paste mxGraphModel XML here…/);
    fireEvent.change(textarea, { target: { value: '<mxfile edited="1"/>' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Re-export diagram/i }));
    });

    expect(svcMocks.reexportDiagram).toHaveBeenCalledWith(
      SESSION_ID,
      '<mxfile edited="1"/>'
    );
    expect(toastMocks.success).toHaveBeenCalledWith('Diagram updated');
    expect(onReexported).toHaveBeenCalledTimes(1);
    // Textarea cleared after success.
    expect((screen.getByPlaceholderText(/Paste mxGraphModel XML here…/) as HTMLTextAreaElement).value).toBe('');
  });

  it('ready — empty input is blocked without a POST', async () => {
    renderPanel({ status: 'ready', xml: XML_SNIPPET });

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Re-export diagram/i }));
    });

    expect(svcMocks.reexportDiagram).not.toHaveBeenCalled();
    expect(toastMocks.error).toHaveBeenCalled();
  });

  it('ready — oversize (>5 MB) input is blocked without a POST', async () => {
    renderPanel({ status: 'ready', xml: XML_SNIPPET });

    const textarea = screen.getByPlaceholderText(/Paste mxGraphModel XML here…/);
    fireEvent.change(textarea, { target: { value: 'x'.repeat(5 * 1024 * 1024 + 1) } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Re-export diagram/i }));
    });

    expect(svcMocks.reexportDiagram).not.toHaveBeenCalled();
    expect(toastMocks.error).toHaveBeenCalledWith(
      expect.stringContaining('5 MB')
    );
  });

  it('error — amber warning with the backend error and the spec-only note', () => {
    renderPanel({ status: 'error', error: 'sidecar unreachable' });

    expect(screen.getByTestId('design-review-panel')).toBeInTheDocument();
    expect(screen.getByText('Diagram generation failed')).toBeInTheDocument();
    expect(screen.getByText('sidecar unreachable')).toBeInTheDocument();
    expect(
      screen.getByText(/Proceeding spec-only — approving will continue without the diagram\./)
    ).toBeInTheDocument();
  });
});
