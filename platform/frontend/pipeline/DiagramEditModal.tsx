// SPDX-License-Identifier: MPL-2.0
/**
 * BUG 5 — in-app draw.io editor modal ("Edit diagram").
 *
 * Embeds the sidecar editor PRELOADED with the current diagram via the #R
 * fragment in EDITABLE mode (no edit=_none, no lightbox, proto=json) and
 * bridges the standard draw.io embed postMessage protocol (semantics pinned
 * from the bundled app.min.js — see pipeline/editorUrl.ts):
 *   iframe -> parent : {"event":"init"}                    (once, on load)
 *   parent -> iframe : {"action":"export","format":"xml"} (JSON string)
 *   iframe -> parent : {"event":"export","format":"xml","xml":"<mxfile …>"}
 * "Save & apply changes" collects that XML, validates it, POSTs it through
 * the EXISTING re-export endpoint (workflowService.reexportDiagram →
 * POST /api/workflow/{id}/diagram/re-export, which overwrites the artifact,
 * re-stamps metadata and re-broadcasts diagram_ready). The host then refetches
 * and renders the deterministic change summary (pipeline/diagramDiff).
 *
 * FALLBACK (mandatory): when the fragment cannot be built (no CompressionStream),
 * the bridge never initializes, or the export times out, the modal degrades to
 * a textarea prefilled with the current XML — same save path, same validation.
 */
import React, { useEffect, useRef, useState } from 'react';
import Modal from '../ui/Modal';
import Button from '../ui/Button';
import Spinner from '../ui/Spinner';
import toast from 'react-hot-toast';
import { Save, TriangleAlert } from 'lucide-react';
import { workflowService } from '../services/workflowService';

/** Mirrors DesignReviewPanel: nginx client_max_body_size 6m headroom. */
const MAX_REEXPORT_BYTES = 5 * 1024 * 1024;
const EXPORT_TIMEOUT_MS = 10_000;
const INIT_TIMEOUT_MS = 15_000;

export interface DiagramEditModalProps {
  isOpen: boolean;
  onClose: () => void;
  sessionId: string;
  /** Current diagram XML — prefills the fallback textarea. */
  currentXml: string;
  /** Editable editor URL (#R fragment + proto=json); null -> fallback-only. */
  editUrl: string | null;
  /** Fired after a successful re-export POST (host refetches the diagram). */
  onSaved?: () => void;
  /** Test seam: shortened init-degrade timeout (default 15 s). */
  initTimeoutMs?: number;
}

/** The bundle answers xml-export via .xml (png/svg also set .data) — accept both. */
const pickExportedXml = (msg: Record<string, unknown>): string | null => {
  if (typeof msg.xml === 'string' && msg.xml.trim()) return msg.xml;
  if (typeof msg.data === 'string' && msg.data.trim()) return msg.data;
  return null;
};

/** Tolerate base64+deflate payloads (draw.io compresses on some export paths). */
const maybeDecompress = async (value: string): Promise<string> => {
  const trimmed = value.trim();
  if (trimmed.startsWith('<')) return trimmed;
  try {
    const binary = atob(trimmed);
    const bytes = Uint8Array.from(binary, (ch) => ch.charCodeAt(0));
    if (typeof DecompressionStream !== 'undefined') {
      const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('deflate'));
      const buf = new Uint8Array(await new Response(stream).arrayBuffer());
      const decoded = new TextDecoder().decode(buf);
      if (decoded.trim().startsWith('<')) return decoded;
    }
  } catch {
    /* not base64/deflate — return as-is and let validation reject it */
  }
  return trimmed;
};

const DiagramEditModal: React.FC<DiagramEditModalProps> = ({
  isOpen,
  sessionId,
  currentXml,
  editUrl,
  onClose,
  onSaved,
  initTimeoutMs = INIT_TIMEOUT_MS,
}) => {
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const initTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const exportWaitRef = useRef<{
    resolve: (value: string | null) => void;
    timer: ReturnType<typeof setTimeout> | null;
  } | null>(null);
  const [bridgeReady, setBridgeReady] = useState(false);
  const [bridgeFailed, setBridgeFailed] = useState(false);
  const [fallbackOpen, setFallbackOpen] = useState(false);
  const [draftXml, setDraftXml] = useState(currentXml);
  const [isSaving, setIsSaving] = useState(false);

  // Reset bridge/session state every time the modal opens.
  useEffect(() => {
    if (!isOpen) return;
    setBridgeReady(false);
    setBridgeFailed(false);
    setFallbackOpen(false);
    setDraftXml(currentXml);
    setIsSaving(false);
  }, [isOpen, currentXml]);

  // postMessage bridge: init handshake + export collection. The bundle checks
  // event.source === window.parent, so we mirror that check here.
  useEffect(() => {
    if (!isOpen || !editUrl) return;
    const onMessage = (event: MessageEvent) => {
      const frame = iframeRef.current;
      if (!frame || event.source !== frame.contentWindow) return;
      let msg: unknown;
      try {
        msg = typeof event.data === 'string' ? JSON.parse(event.data) : event.data;
      } catch {
        return;
      }
      if (!msg || typeof msg !== 'object') return;
      const record = msg as Record<string, unknown>;
      if (record.event === 'init') {
        // Healthy bridge — DISARM the degrade timer. Leaving it armed used to
        // force a healthy editor into the textarea fallback 15 s in (observed
        // live: Save vanished mid-edit while the canvas was fine).
        if (initTimerRef.current) {
          clearTimeout(initTimerRef.current);
          initTimerRef.current = null;
        }
        setBridgeReady(true);
        return;
      }
      if (record.event === 'export' && exportWaitRef.current) {
        const wait = exportWaitRef.current;
        exportWaitRef.current = null;
        if (wait.timer) clearTimeout(wait.timer);
        wait.resolve(pickExportedXml(record));
      }
    };
    window.addEventListener('message', onMessage);
    // No init within the budget -> the bridge cannot be trusted; degrade now.
    initTimerRef.current = setTimeout(() => {
      setBridgeFailed(true);
      setFallbackOpen(true);
    }, initTimeoutMs);
    return () => {
      window.removeEventListener('message', onMessage);
      if (initTimerRef.current) {
        clearTimeout(initTimerRef.current);
        initTimerRef.current = null;
      }
      if (exportWaitRef.current?.timer) clearTimeout(exportWaitRef.current.timer);
      exportWaitRef.current = null;
    };
  }, [isOpen, editUrl, initTimeoutMs]);

  const submitXml = async (raw: string): Promise<boolean> => {
    const xml = await maybeDecompress(raw);
    if (!xml.trim().startsWith('<')) {
      toast.error('The editor returned unreadable XML — use the paste fallback below.');
      setFallbackOpen(true);
      return false;
    }
    if (new Blob([xml]).size > MAX_REEXPORT_BYTES) {
      toast.error('Diagram XML exceeds the 5 MB re-export limit.');
      return false;
    }
    let doc: Document;
    try {
      doc = new DOMParser().parseFromString(xml, 'text/xml');
    } catch {
      toast.error('That XML could not be parsed — nothing was saved.');
      return false;
    }
    if (
      doc.querySelector('parsererror') ||
      (doc.getElementsByTagName('mxfile').length === 0 &&
        doc.getElementsByTagName('mxGraphModel').length === 0)
    ) {
      toast.error('That XML is not a valid draw.io diagram — nothing was saved.');
      return false;
    }
    setIsSaving(true);
    try {
      await workflowService.reexportDiagram(sessionId, xml);
      toast.success('Diagram updated');
      onSaved?.();
      onClose();
      return true;
    } catch (err: any) {
      toast.error(`Diagram re-export failed: ${err?.message || 'unknown error'}`);
      return false;
    } finally {
      setIsSaving(false);
    }
  };

  const handleSaveFromEditor = async () => {
    const frame = iframeRef.current;
    // Capture the contentWindow in a local const: TS narrowing does not
    // survive into the promise/setTimeout closure below.
    const win = frame?.contentWindow ?? null;
    if (!frame || !win) {
      setFallbackOpen(true);
      return;
    }
    const exported = await new Promise<string | null>((resolve) => {
      const timer = setTimeout(() => {
        exportWaitRef.current = null;
        resolve(null);
      }, EXPORT_TIMEOUT_MS);
      exportWaitRef.current = { resolve, timer };
      win.postMessage(JSON.stringify({ action: 'export', format: 'xml' }), '*');
    });
    if (exported == null) {
      toast.error('The editor did not return the diagram in time — use the paste fallback below.');
      setFallbackOpen(true);
      return;
    }
    await submitXml(exported);
  };

  const usingFallback = !editUrl || bridgeFailed || fallbackOpen;

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title="Edit architecture diagram"
      subtitle="Edit the design, then save. Changes carry back to the review page, and code generation follows the updated diagram."
      size="full"
      flush
      closeOnBackdrop={!isSaving}
      data-testid="diagram-edit-modal"
    >
      <div className="flex h-[calc(100vh-14rem)] min-h-[420px] w-full flex-col gap-3 p-4 sm:p-5">
        {editUrl && (
          <iframe
            ref={iframeRef}
            src={editUrl}
            title="Draw.io diagram editor"
            data-testid="diagram-edit-frame"
            className={
              usingFallback
                ? 'hidden'
                : 'w-full flex-1 rounded-xl border border-slate-200 dark:border-slate-700 bg-white'
            }
          />
        )}

        {usingFallback && (
          <>
            <div className="shrink-0 flex items-start gap-2 rounded-lg border border-amber-200 dark:border-amber-900/40 bg-amber-50 dark:bg-amber-950/30 px-3 py-2 text-xs font-medium text-amber-800 dark:text-amber-300">
              <TriangleAlert size={14} className="mt-0.5 shrink-0" />
              <span>
                {editUrl
                  ? 'The embedded editor did not respond — saving via pasted XML below instead. Any unsaved canvas edits were NOT captured.'
                  : 'The embedded editor could not be preloaded in this browser — paste the diagram XML below instead (the "Replace diagram…" panel on the review card works too).'}
              </span>
            </div>
            <div className="shrink-0 space-y-2">
              <label
                htmlFor={`diagram-edit-draft-${sessionId}`}
                className="block text-xs font-semibold text-slate-600 dark:text-slate-300"
              >
                Diagram XML (mxfile)
              </label>
              <textarea
                id={`diagram-edit-draft-${sessionId}`}
                value={draftXml}
                onChange={(event) => setDraftXml(event.target.value)}
                rows={8}
                data-testid="diagram-edit-draft"
                placeholder="Paste mxGraphModel XML here…"
                className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-gray-900 dark:text-gray-100 p-3 font-mono text-xs"
              />
            </div>
          </>
        )}

        <div className="shrink-0 flex items-center justify-end gap-2 border-t border-slate-200 dark:border-slate-700 pt-3">
          {!usingFallback && !bridgeReady && (
            <span className="mr-auto inline-flex items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
              <Spinner size="xs" /> Editor loading…
            </span>
          )}
          <Button variant="ghost" size="sm" onClick={onClose} disabled={isSaving}>
            Cancel
          </Button>
          {editUrl && !usingFallback && (
            <Button
              variant="primary"
              size="sm"
              onClick={() => {
                void handleSaveFromEditor();
              }}
              isLoading={isSaving}
              disabled={isSaving || !bridgeReady}
              data-testid="diagram-save-editor"
            >
              <Save size={15} className="mr-2" />
              Save &amp; apply changes
            </Button>
          )}
          {usingFallback && (
            <Button
              variant="primary"
              size="sm"
              onClick={() => {
                void submitXml(draftXml);
              }}
              isLoading={isSaving}
              disabled={isSaving || !draftXml.trim()}
              data-testid="diagram-save-fallback"
            >
              Save XML
            </Button>
          )}
        </div>
      </div>
    </Modal>
  );
};

export default DiagramEditModal;