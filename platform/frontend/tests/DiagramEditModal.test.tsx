// SPDX-License-Identifier: MPL-2.0
/**
 * BUG 5 — edit modal: postMessage bridge happy path, mandatory fallback
 * textarea, XML validation, size guard, and the re-export POST contract.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import DiagramEditModal from '../pipeline/DiagramEditModal';

const svcMocks = vi.hoisted(() => ({ reexportDiagram: vi.fn() }));
const toastMocks = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));

vi.mock('../services/workflowService', async () => {
  const actual = await vi.importActual<typeof import('../services/workflowService')>(
    '../services/workflowService'
  );
  return {
    ...actual,
    workflowService: { ...actual.workflowService, reexportDiagram: svcMocks.reexportDiagram },
  };
});

vi.mock('react-hot-toast', () => ({
  default: { success: toastMocks.success, error: toastMocks.error },
}));

const SESSION = 'sess-edit-modal';
const CURRENT_XML = '<mxfile><diagram><mxGraphModel><root><mxCell id="v1" value="Old" vertex="1" parent="0"/></root></mxGraphModel></diagram></mxfile>';
const EDITED_XML = '<mxfile><diagram><mxGraphModel><root><mxCell id="v1" value="New" vertex="1" parent="0"/><mxCell id="v2" value="Added" vertex="1" parent="0"/></root></mxGraphModel></diagram></mxfile>';
const EDIT_URL = 'http://localhost:6002/drawio/index.html?splash=0&chrome=0&embed=1&proto=json#Rabc';

const renderModal = (props: Partial<React.ComponentProps<typeof DiagramEditModal>> = {}) => {
  const onClose = vi.fn();
  const onSaved = vi.fn();
  render(
    <DiagramEditModal
      isOpen
      onClose={onClose}
      sessionId={SESSION}
      currentXml={CURRENT_XML}
      editUrl={EDIT_URL}
      onSaved={onSaved}
      {...props}
    />,
  );
  return { onClose, onSaved };
};

/** Deliver a message event that passes the modal's source===contentWindow check. */
const postFromFrame = (frame: HTMLIFrameElement, payload: unknown) => {
  const data = typeof payload === 'string' ? payload : JSON.stringify(payload);
  const event = new MessageEvent('message', { data });
  // jsdom MessageEventInit supports `source`; defineProperty belt-and-braces.
  Object.defineProperty(event, 'source', { value: frame.contentWindow });
  window.dispatchEvent(event);
};

beforeEach(() => {
  svcMocks.reexportDiagram.mockReset().mockResolvedValue({ success: true, data: { artifact_key: 'artifacts/k' } });
  toastMocks.success.mockReset();
  toastMocks.error.mockReset();
});

afterEach(() => {
  vi.clearAllMocks();
});

describe('DiagramEditModal (BUG 5)', () => {
  it('bridge happy path: init enables Save; export response is POSTed via reexportDiagram', async () => {
    const { onClose, onSaved } = renderModal();
    const frame = screen.getByTestId('diagram-edit-frame') as HTMLIFrameElement;

    await act(async () => {
      postFromFrame(frame, { event: 'init' });
    });
    const save = screen.getByTestId('diagram-save-editor');
    expect(save).not.toBeDisabled();

    fireEvent.click(save);
    await act(async () => {
      postFromFrame(frame, { event: 'export', format: 'xml', xml: EDITED_XML });
    });

    await waitFor(() => expect(svcMocks.reexportDiagram).toHaveBeenCalledWith(SESSION, EDITED_XML));
    expect(toastMocks.success).toHaveBeenCalledWith('Diagram updated');
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('fallback mode (editUrl null): textarea prefilled with current XML; save posts it', async () => {
    const { onClose } = renderModal({ editUrl: null });
    const draft = screen.getByTestId('diagram-edit-draft') as HTMLTextAreaElement;
    expect(draft.value).toBe(CURRENT_XML);
    fireEvent.change(draft, { target: { value: EDITED_XML } });
    await act(async () => {
      fireEvent.click(screen.getByTestId('diagram-save-fallback'));
    });
    await waitFor(() => expect(svcMocks.reexportDiagram).toHaveBeenCalledWith(SESSION, EDITED_XML));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('rejects non-diagram XML without posting', async () => {
    renderModal({ editUrl: null });
    const draft = screen.getByTestId('diagram-edit-draft') as HTMLTextAreaElement;
    fireEvent.change(draft, { target: { value: '<html><body>hello</body></html>' } });
    await act(async () => {
      fireEvent.click(screen.getByTestId('diagram-save-fallback'));
    });
    expect(svcMocks.reexportDiagram).not.toHaveBeenCalled();
    expect(toastMocks.error).toHaveBeenCalledWith(expect.stringContaining('not a valid draw.io diagram'));
  });

  it('enforces the 5 MB guard', async () => {
    renderModal({ editUrl: null });
    const draft = screen.getByTestId('diagram-edit-draft') as HTMLTextAreaElement;
    fireEvent.change(draft, { target: { value: '<mxfile>' + 'x'.repeat(5 * 1024 * 1024) + '</mxfile>' } });
    await act(async () => {
      fireEvent.click(screen.getByTestId('diagram-save-fallback'));
    });
    expect(svcMocks.reexportDiagram).not.toHaveBeenCalled();
    expect(toastMocks.error).toHaveBeenCalledWith(expect.stringContaining('5 MB'));
  });

  it('backend failure surfaces an error toast and keeps the modal open', async () => {
    const { onClose } = renderModal({ editUrl: null });
    svcMocks.reexportDiagram.mockRejectedValue(new Error('minio down'));
    const draft = screen.getByTestId('diagram-edit-draft') as HTMLTextAreaElement;
    fireEvent.change(draft, { target: { value: EDITED_XML } });
    await act(async () => {
      fireEvent.click(screen.getByTestId('diagram-save-fallback'));
    });
    await waitFor(() => expect(toastMocks.error).toHaveBeenCalledWith(expect.stringContaining('minio down')));
    expect(onClose).not.toHaveBeenCalled();
  });

  it('a HEALTHY bridge cancels the degrade timer — Save stays enabled past INIT_TIMEOUT', async () => {
    // Regression: the init-timeout timer used to stay armed after {event:"init"}
    // arrived, so a perfectly healthy editor was force-degraded to the textarea
    // fallback 15 s into the session (observed live: Save vanished mid-edit).
    renderModal({ initTimeoutMs: 400 });
    const frame = screen.getByTestId('diagram-edit-frame') as HTMLIFrameElement;

    await act(async () => {
      postFromFrame(frame, { event: 'init' }); // handshake at ~t0
    });
    // Outlive the (shortened) init timeout by a wide margin.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 900));
    });

    expect(screen.queryByTestId('diagram-edit-draft')).not.toBeInTheDocument(); // never degraded
    const save = screen.getByTestId('diagram-save-editor');
    expect(save).not.toBeDisabled();
  });

  it('an UNANSWERED bridge still degrades to the fallback textarea', async () => {
    // The timer must keep its protective job when init NEVER arrives.
    renderModal({ initTimeoutMs: 300 });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 700));
    });
    expect(screen.getByTestId('diagram-edit-draft')).toBeInTheDocument();
    expect(screen.getByTestId('diagram-save-fallback')).toBeInTheDocument();
  });
});