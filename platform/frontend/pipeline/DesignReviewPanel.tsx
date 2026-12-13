// SPDX-License-Identifier: MPL-2.0
import React, { useEffect, useRef, useState } from 'react';
import { motion } from 'framer-motion';
import toast from 'react-hot-toast';
import { DraftingCompass, ExternalLink, Upload, AlertTriangle } from 'lucide-react';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Spinner from '../ui/Spinner';
import { workflowService } from '../services/workflowService';
import type { DiagramInfo } from '../types';

export interface DesignReviewPanelProps {
  sessionId: string;
  diagram: DiagramInfo; // non-null guaranteed by caller
  onReexported?: () => void; // host refetches XML after successful re-export
  editorUrl?: string; // default below
}

const DEFAULT_EDITOR_URL =
  (import.meta.env.VITE_DIAGRAMMER_EDITOR_URL as string | undefined) ||
  'http://localhost:6002';

// nginx `client_max_body_size 6m` (platform/frontend/nginx.conf) is stricter
// than the backend's 10 MB ARTIFACT_MAX_SIZE — guard before we post.
const MAX_REEXPORT_BYTES = 5 * 1024 * 1024;
const PREVIEW_LINE_LIMIT = 200;

/**
 * Build a read-only draw.io editor deep link for the given diagram XML.
 *
 * The sidecar bundles the full draw.io engine (with the AWS4 stencil/icon
 * libraries), so embedding its editor page renders the diagram with real
 * AWS logos — the raw backend SVG cannot do that. The ``#R`` fragment is
 * raw-deflate + standard base64 of the mxfile XML (the format draw.io's
 * own URL loader expects). Returns null when CompressionStream is missing
 * (very old browsers) so the caller can fall back to the XML view.
 */
async function buildEditorPreviewUrl(
  xml: string,
  editorBase: string,
): Promise<string | null> {
  try {
    if (typeof CompressionStream === 'undefined' || !xml.trim()) return null;
    const cs = new CompressionStream('deflate-raw');
    const stream = new Blob([new TextEncoder().encode(xml)])
      .stream()
      .pipeThrough(cs);
    const buf = new Uint8Array(await new Response(stream).arrayBuffer());
    let binary = '';
    const CHUNK = 0x8000;
    for (let i = 0; i < buf.length; i += CHUNK) {
      binary += String.fromCharCode(...buf.subarray(i, i + CHUNK));
    }
    const base = editorBase.replace(/\/+$/, '');
    // lightbox=1 selects draw.io's chromeless viewer, which auto-fits AND
    // centres the diagram in the frame (chromelessResize). Without it the
    // full editor renders at the content's native top-left origin, so the
    // diagram sits off-centre whenever the LLM places it away from (0,0).
    return `${base}/drawio/index.html?splash=0&chrome=0&edit=_none&lightbox=1#R${btoa(binary)}`;
  } catch {
    return null;
  }
}

const DesignReviewPanel: React.FC<DesignReviewPanelProps> = ({
  sessionId,
  diagram,
  onReexported,
  editorUrl = DEFAULT_EDITOR_URL,
}) => {
  const [xmlDraft, setXmlDraft] = useState('');
  const [isUploading, setIsUploading] = useState(false);
  const [showAllLines, setShowAllLines] = useState(false);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Visual preview: embed the sidecar's read-only draw.io editor with the
  // diagram loaded via its #R deep-link fragment — renders real AWS icons.
  useEffect(() => {
    let cancelled = false;
    const xml = diagram.xml ?? '';
    if (!xml.trim()) {
      setPreviewUrl(null);
      return;
    }
    buildEditorPreviewUrl(xml, editorUrl).then((url) => {
      if (!cancelled) setPreviewUrl(url);
    });
    return () => {
      cancelled = true;
    };
  }, [diagram.xml, editorUrl]);

  const handleFilePick = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      setXmlDraft(String(reader.result ?? ''));
      setShowAllLines(false);
    };
    reader.readAsText(file);
    // Allow picking the same file twice in a row.
    event.target.value = '';
  };

  const handleSubmitReexport = async () => {
    const xml = xmlDraft.trim();
    if (!xml) {
      toast.error('Paste or load the .drawio XML before re-exporting.');
      return;
    }
    if (new Blob([xml]).size > MAX_REEXPORT_BYTES) {
      toast.error('Diagram XML exceeds the 5 MB re-export limit.');
      return;
    }
    setIsUploading(true);
    try {
      await workflowService.reexportDiagram(sessionId, xml);
      toast.success('Diagram updated');
      setXmlDraft('');
      setShowAllLines(false);
      onReexported?.();
    } catch (err: any) {
      toast.error(`Diagram re-export failed: ${err?.message || 'unknown error'}`);
    } finally {
      setIsUploading(false);
    }
  };

  const renderReadyBody = () => {
    const xml = diagram.xml ?? '';
    const hasXml = xml.trim().length > 0;
    const lines = hasXml ? xml.split('\n') : [];
    const tooLong = lines.length > PREVIEW_LINE_LIMIT;
    const visibleLines =
      tooLong && !showAllLines ? lines.slice(0, PREVIEW_LINE_LIMIT) : lines;

    return (
      <>
        {hasXml && previewUrl && (
          <div className="mt-4 w-full">
            <p className="mb-2 text-sm font-medium text-gray-700 dark:text-gray-300">
              Architecture diagram
            </p>
            <iframe
              src={previewUrl}
              title={`Architecture diagram preview — ${sessionId}`}
              data-testid="diagram-preview-frame"
              className="w-full h-[26rem] rounded-lg border border-slate-200 dark:border-slate-700 bg-white"
            />
          </div>
        )}
        {hasXml ? (
          <div className="mt-4 w-full">
            <details className="w-full">
              <summary className="cursor-pointer select-none text-sm font-medium text-gray-700 dark:text-gray-300">
                Diagram preview (mxGraphModel XML)
              </summary>
              <div className="mt-2 bg-gray-900 rounded-lg p-4 max-h-96 overflow-y-auto w-full">
                <pre className="text-xs text-gray-300 whitespace-pre-wrap font-mono break-words">
                  {visibleLines.join('\n')}
                </pre>
                {tooLong && (
                  <button
                    type="button"
                    onClick={() => setShowAllLines((prev) => !prev)}
                    className="mt-2 text-xs font-medium text-blue-400 hover:text-blue-300"
                  >
                    {showAllLines ? 'Show less' : `Show all (${lines.length} lines)`}
                  </button>
                )}
              </div>
            </details>
          </div>
        ) : (
          <p className="mt-4 text-sm text-gray-500 dark:text-gray-400">
            Preview unavailable — the diagram artifact could not be read. You can
            still open the editor or re-export a hand-edited file below.
          </p>
        )}

        <div className="mt-4 flex flex-col space-y-2">
          <a
            href={editorUrl}
            target="_blank"
            rel="noopener noreferrer"
            data-testid="diagram-editor-link"
            className="inline-flex items-center justify-center px-4 py-2 text-sm font-semibold rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 text-slate-700 hover:bg-slate-100 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700 transition-colors"
          >
            <ExternalLink size={16} className="mr-2 inline" />
            Open diagram editor
          </a>
          <p className="text-xs text-gray-500 dark:text-gray-400">
            Edits happen in the diagram editor — export the .drawio file there,
            then re-export it below. (No per-session deep link exists yet.)
          </p>
        </div>

        <div className="mt-4 w-full border-t border-slate-100 dark:border-slate-800 pt-4">
          <label
            htmlFor={`diagram-reexport-${sessionId}`}
            className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-2"
          >
            Re-export hand-edited XML
          </label>
          <textarea
            id={`diagram-reexport-${sessionId}`}
            value={xmlDraft}
            onChange={(event) => setXmlDraft(event.target.value)}
            placeholder="Paste mxGraphModel XML here…"
            rows={6}
            className="w-full font-mono text-xs rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-gray-900 dark:text-gray-100 p-3"
          />
          <div className="mt-2 flex items-center space-x-3">
            <input
              ref={fileInputRef}
              type="file"
              accept=".drawio,.xml"
              data-testid="diagram-file-input"
              onChange={handleFilePick}
              className="text-xs text-gray-500 dark:text-gray-400"
            />
            <Button
              variant="primary"
              onClick={handleSubmitReexport}
              isLoading={isUploading}
              disabled={isUploading}
            >
              {isUploading ? 'Re-exporting…' : (
                <>
                  <Upload size={16} className="mr-2 inline" />
                  Re-export diagram
                </>
              )}
            </Button>
          </div>
        </div>
      </>
    );
  };

  return (
    <motion.div
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: 'auto' }}
      exit={{ opacity: 0, height: 0 }}
      transition={{ type: 'spring', stiffness: 300, damping: 30 }}
      className="w-full overflow-hidden"
    >
      <Card
        className="w-full p-6 mb-6 rounded-xl"
        data-testid="design-review-panel"
      >
        {diagram.status === 'pending' && (
          <div className="flex items-start space-x-3">
            <div className="mt-1 flex-shrink-0 text-brand-primary">
              <Spinner size="md" data-testid="diagram-pending-spinner" />
            </div>
            <div>
              <h3 className="text-lg font-semibold text-gray-900 dark:text-gray-100">
                Generating architecture diagram…
              </h3>
              <p className="text-sm text-gray-600 dark:text-gray-400 mt-1">
                You can approve to proceed — the diagram never blocks generation.
              </p>
            </div>
          </div>
        )}

        {diagram.status === 'ready' && (
          <div className="flex items-start space-x-3">
            <div className="mt-1 flex-shrink-0">
              <div className="w-8 h-8 rounded-full bg-blue-100 dark:bg-blue-900/50 flex items-center justify-center text-blue-600 dark:text-blue-400">
                <DraftingCompass size={18} />
              </div>
            </div>
            <div className="flex-1 w-full overflow-hidden">
              <h3 className="text-lg font-semibold text-gray-900 dark:text-gray-100">
                Architecture Design Ready
              </h3>
              <p className="text-sm text-gray-600 dark:text-gray-400 mt-1 mb-2">
                Review the generated infrastructure design before approving. You
                may approve to proceed even without inspecting the diagram.
              </p>
              {renderReadyBody()}
            </div>
          </div>
        )}

        {diagram.status === 'error' && (
          <div className="flex items-start space-x-3">
            <div className="mt-1 flex-shrink-0 text-amber-500">
              <AlertTriangle size={20} />
            </div>
            <div>
              <h3 className="text-lg font-semibold text-gray-900 dark:text-gray-100">
                Diagram generation failed
              </h3>
              {diagram.error && (
                <p className="text-sm text-amber-700 dark:text-amber-400 mt-1">
                  {diagram.error}
                </p>
              )}
              <p className="text-sm text-gray-600 dark:text-gray-400 mt-1">
                Proceeding spec-only — approving will continue without the diagram.
              </p>
            </div>
          </div>
        )}
      </Card>
    </motion.div>
  );
};

export default DesignReviewPanel;
