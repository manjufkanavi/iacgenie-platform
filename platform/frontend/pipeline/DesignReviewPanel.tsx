// SPDX-License-Identifier: MPL-2.0
import React, { useEffect, useRef, useState } from 'react';
import { motion } from 'framer-motion';
import toast from 'react-hot-toast';
import { DraftingCompass, ExternalLink, Upload, Maximize2, Pencil, CheckCircle2 } from 'lucide-react';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Spinner from '../ui/Spinner';
import { workflowService } from '../services/workflowService';
import { buildEditorUrl } from './editorUrl';
import DiagramEditModal from './DiagramEditModal';
import { diffDiagrams, type DiagramDiffSummary } from './diagramDiff';
import type { DiagramInfo } from '../types';

export interface DesignReviewPanelProps {
  sessionId: string;
  diagram: DiagramInfo; // non-null guaranteed by caller
  onReexported?: () => void; // host refetches XML after successful re-export
  editorUrl?: string; // default below
  /** T6 — true when nested inside InlineReviewPanel's merged review card. */
  embedded?: boolean;
}

const DEFAULT_EDITOR_URL =
  (import.meta.env.VITE_DIAGRAMMER_EDITOR_URL as string | undefined) ||
  'http://localhost:6002';

// nginx `client_max_body_size 6m` (platform/frontend/nginx.conf) is stricter
// than the backend's 10 MB ARTIFACT_MAX_SIZE — guard before we post.
const MAX_REEXPORT_BYTES = 5 * 1024 * 1024;
const PREVIEW_LINE_LIMIT = 200;

const DesignReviewPanel: React.FC<DesignReviewPanelProps> = ({
  sessionId,
  diagram,
  onReexported,
  editorUrl = DEFAULT_EDITOR_URL,
  embedded = false,
}) => {
  const [xmlDraft, setXmlDraft] = useState('');
  const [isUploading, setIsUploading] = useState(false);
  const [showAllLines, setShowAllLines] = useState(false);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const advancedRef = useRef<HTMLDetailsElement>(null);
  const xmlDraftRef = useRef<HTMLTextAreaElement>(null);

  // BUG 5 — edit modal + deterministic change summary. The baseline XML is
  // latched when the editor opens; after a successful re-export the host
  // refetches and the NEW diagram.xml prop lands here — diff against baseline,
  // render the summary card, consume the baseline.
  const [editorOpen, setEditorOpen] = useState(false);
  const [editUrl, setEditUrl] = useState<string | null>(null);
  const [reexportDiff, setReexportDiff] = useState<DiagramDiffSummary | null>(null);
  const baselineXmlRef = useRef<string | null>(null);
  const savedRef = useRef(false);

  const openEditor = async () => {
    const xml = diagram.xml ?? '';
    baselineXmlRef.current = xml || null;
    savedRef.current = false;
    setReexportDiff(null);
    const url = await buildEditorUrl(xml, editorUrl, { editable: true });
    setEditUrl(url);
    setEditorOpen(true);
  };

  const handleEditorClose = () => {
    setEditorOpen(false);
    // Cancel without saving -> drop the baseline; a save keeps it until the
    // refetched XML lands and the diff effect consumes it.
    if (!savedRef.current && baselineXmlRef.current !== null && (diagram.xml ?? null) === baselineXmlRef.current) {
      baselineXmlRef.current = null;
    }
  };

  useEffect(() => {
    const baseline = baselineXmlRef.current;
    const next = diagram.xml ?? null;
    if (baseline === null || next === null || baseline === next) return;
    setReexportDiff(diffDiagrams(baseline, next));
    baselineXmlRef.current = null; // consume
  }, [diagram.xml]);

  // Visual preview: embed the sidecar's read-only draw.io editor with the
  // diagram loaded via its #R deep-link fragment — renders real AWS icons.
  useEffect(() => {
    let cancelled = false;
    const xml = diagram.xml ?? '';
    if (!xml.trim()) {
      setPreviewUrl(null);
      return;
    }
    buildEditorUrl(xml, editorUrl).then((url) => {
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

  const openAdvanced = () => {
    if (advancedRef.current) advancedRef.current.open = true;
    xmlDraftRef.current?.focus();
  };

  const statusChip =
    diagram.status === 'ready'
      ? 'bg-green-50 dark:bg-green-950 text-green-700 dark:text-green-400 border-green-200 dark:border-green-900'
      : diagram.status === 'pending'
        ? 'bg-amber-50 dark:bg-amber-950/40 text-amber-700 dark:text-amber-400 border-amber-200 dark:border-amber-900/40'
        : 'bg-red-50 dark:bg-red-950/40 text-red-700 dark:text-red-400 border-red-200 dark:border-red-900/40';

  const renderPreviewColumn = () => {
    if (diagram.status === 'pending') {
      return (
        <div className="min-w-0">
          {/* Honest pending skeleton — the shape the preview will occupy. */}
          <div className="h-[26rem] rounded-xl border border-dashed border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/40 relative overflow-hidden">
            <div
              className="absolute inset-y-0 w-1/3 bg-gradient-to-r from-transparent via-white/60 dark:via-white/10 to-transparent"
              style={{ animation: 'shimmer 1.6s ease-in-out infinite' }}
            />
          </div>
          <div className="flex items-center gap-2 mt-3">
            <Spinner size="sm" data-testid="diagram-pending-spinner" />
            <DraftingCompass size={20} className="text-brand-primary" />
            <h3 className="text-base font-semibold text-gray-900 dark:text-gray-100">
              Generating architecture diagram…
            </h3>
          </div>
          <p className="text-[13px] text-slate-500 dark:text-slate-400 mt-1">
            Approval unlocks as soon as the diagram is ready.
          </p>
        </div>
      );
    }

    if (diagram.status === 'error') {
      return (
        <div className="min-w-0">
          <h3 className="text-base font-semibold text-gray-900 dark:text-gray-100">
            Diagram generation failed
          </h3>
          {diagram.error && (
            <p className="text-sm text-red-700 dark:text-red-400 mt-1">{diagram.error}</p>
          )}
          <p className="text-sm text-gray-600 dark:text-gray-400 mt-1">
            Proceeding spec-only — approving will continue without the diagram.
          </p>
        </div>
      );
    }

    // ready
    const xml = diagram.xml ?? '';
    const hasXml = xml.trim().length > 0;
    const lines = hasXml ? xml.split('\n') : [];
    const tooLong = lines.length > PREVIEW_LINE_LIMIT;
    const visibleLines =
      tooLong && !showAllLines ? lines.slice(0, PREVIEW_LINE_LIMIT) : lines;

    return (
      <div className="min-w-0">
        <h3 className="text-base font-semibold text-gray-900 dark:text-gray-100">
          Architecture Design Ready
        </h3>
        <p className="text-sm text-gray-600 dark:text-gray-400 mt-1 mb-3">
          Review the generated infrastructure design below, then approve to start code generation.
        </p>

        {reexportDiff && (
          <div
            data-testid="diagram-diff-card"
            className="mb-4 rounded-xl border border-slate-200 dark:border-slate-700 bg-white/70 dark:bg-slate-800/50 p-4"
          >
            <div className="flex items-center justify-between gap-2">
              <h4 className="flex items-center gap-2 text-sm font-bold text-slate-900 dark:text-white">
                <CheckCircle2 size={15} className="text-emerald-600 dark:text-emerald-400" />
                Diagram changes applied
              </h4>
              <button
                type="button"
                onClick={() => setReexportDiff(null)}
                className="text-xs font-semibold text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200"
              >
                Dismiss
              </button>
            </div>
            {reexportDiff.unparseable ? (
              <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
                The updated diagram could not be summarized automatically — the raw XML above is authoritative.
              </p>
            ) : (
              <>
                <ul className="mt-2 space-y-1 text-xs">
                  {reexportDiff.added.map((label) => (
                    <li key={`add-${label}`} className="font-medium text-emerald-700 dark:text-emerald-400">
                      + Added: {label}
                    </li>
                  ))}
                  {reexportDiff.removed.map((label) => (
                    <li key={`del-${label}`} className="font-medium text-red-700 dark:text-red-400">
                      − Removed: {label}
                    </li>
                  ))}
                  {reexportDiff.renamed.map(({ from, to }) => (
                    <li key={`ren-${from}-${to}`} className="font-medium text-amber-700 dark:text-amber-400">
                      → Renamed: {from} → {to}
                    </li>
                  ))}
                  {(reexportDiff.edgesAdded > 0 || reexportDiff.edgesRemoved > 0) && (
                    <li className="text-slate-600 dark:text-slate-300">
                      Connections: +{reexportDiff.edgesAdded} / −{reexportDiff.edgesRemoved}
                    </li>
                  )}
                  {reexportDiff.added.length === 0 &&
                    reexportDiff.removed.length === 0 &&
                    reexportDiff.renamed.length === 0 &&
                    reexportDiff.edgesAdded === 0 &&
                    reexportDiff.edgesRemoved === 0 && (
                      <li className="italic text-slate-500 dark:text-slate-400">
                        No structural differences detected (layout-only edits).
                      </li>
                    )}
                </ul>
                <p className="mt-3 text-xs text-slate-500 dark:text-slate-400">
                  <strong className="text-slate-700 dark:text-slate-300">How this affects generation:</strong>{' '}
                  code generation follows the updated diagram — the approved design XML is injected into the
                  coder&apos;s prompt, so the generated infrastructure matches what you see here. The
                  specification JSON is not rewritten by diagram edits; where an edit conflicts with the spec,
                  the diagram wins for code generation (iterate on the spec afterwards if needed).
                </p>
              </>
            )}
          </div>
        )}

        {hasXml && previewUrl ? (
          <div className="w-full">
            <div className="flex items-center justify-between mb-2">
              <p className="text-[13px] font-semibold text-slate-700 dark:text-slate-300">
                Architecture diagram
              </p>
              <button
                type="button"
                aria-label="Fullscreen"
                title="Fullscreen"
                onClick={() => window.open(previewUrl!, '_blank', 'noopener')}
                className="inline-flex items-center gap-1.5 h-7 px-2 rounded-md text-xs font-medium text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 transition-colors"
              >
                <Maximize2 size={14} />
                Fullscreen
              </button>
            </div>
            <iframe
              src={previewUrl}
              title={`Architecture diagram preview — ${sessionId}`}
              data-testid="diagram-preview-frame"
              className="w-full h-[26rem] rounded-xl border border-slate-200 dark:border-slate-700 bg-white"
            />
          </div>
        ) : (
          <p className="rounded-lg bg-amber-50 dark:bg-amber-950/30 border border-amber-200 dark:border-amber-900/40 px-3 py-2 text-xs font-medium text-amber-800 dark:text-amber-300">
            Preview unavailable — the diagram artifact could not be read. You can
            still open the editor or re-export a hand-edited file below.
          </p>
        )}

        {/* Progressive disclosure — raw XML is expert territory. */}
        <details ref={advancedRef} className="mt-4 w-full">
          <summary className="cursor-pointer select-none text-sm font-medium text-gray-700 dark:text-gray-300">
            Advanced: view / replace XML
          </summary>
          {hasXml && (
            <div className="mt-2 bg-slate-900 rounded-lg p-3 max-h-64 overflow-auto w-full">
              <pre className="text-xs font-mono text-slate-200 whitespace-pre-wrap break-words">
                {visibleLines.join('\n')}
              </pre>
              {tooLong && (
                <button
                  type="button"
                  onClick={() => setShowAllLines((prev) => !prev)}
                  className="mt-2 text-xs font-medium text-brand-primary hover:text-brand-primary-border"
                >
                  {showAllLines ? 'Show less' : `Show all (${lines.length} lines)`}
                </button>
              )}
            </div>
          )}
          <textarea
            ref={xmlDraftRef}
            id={`diagram-reexport-${sessionId}`}
            value={xmlDraft}
            onChange={(event) => setXmlDraft(event.target.value)}
            placeholder="Paste mxGraphModel XML here…"
            rows={4}
            className="mt-2 font-mono text-xs rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-gray-900 dark:text-gray-100 p-3 w-full"
          />
          {/* Styled dropzone — the native input stays sr-only (queryable/clickable). */}
          <label
            htmlFor={`diagram-file-input-${sessionId}`}
            className="mt-2 flex items-center justify-center gap-2 rounded-lg border border-dashed border-slate-300 dark:border-slate-600 px-4 py-2.5 text-[13px] font-medium text-slate-500 dark:text-slate-400 hover:border-brand-primary hover:text-brand-primary-hover cursor-pointer transition-colors"
          >
            <Upload size={15} />
            Drop .drawio / .xml or browse
            <input
              id={`diagram-file-input-${sessionId}`}
              ref={fileInputRef}
              type="file"
              accept=".drawio,.xml"
              data-testid="diagram-file-input"
              onChange={handleFilePick}
              className="sr-only"
            />
          </label>
          <div className="mt-2">
            <Button
              variant="primary"
              size="sm"
              onClick={handleSubmitReexport}
              isLoading={isUploading}
              disabled={isUploading}
            >
              {isUploading ? 'Re-exporting…' : 'Re-export diagram'}
            </Button>
          </div>
        </details>
      </div>
    );
  };

  const panelCard = (
    <Card
      className={embedded ? 'w-full p-6 rounded-2xl' : 'w-full p-6 mb-6 rounded-2xl'}
      id="design-review-panel"
      data-testid="design-review-panel"
    >
      <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_300px] gap-6">
        {/* LEFT — preview + advanced tools */}
        {renderPreviewColumn()}

        {/* RIGHT rail — status + actions beside the artifact */}
        <div className="w-full space-y-2 lg:sticky lg:top-4 self-start">
          <span
            className={`inline-flex items-center rounded-full px-2.5 py-1 text-xs font-bold uppercase tracking-wide border ${statusChip}`}
          >
            {diagram.status === 'ready'
              ? 'Diagram ready'
              : diagram.status === 'pending'
                ? 'Rendering'
                : 'Diagram failed'}
          </span>

          <div className="w-full space-y-2 pt-2">
            {diagram.status === 'ready' && (diagram.xml ?? '').trim().length > 0 ? (
              <Button
                variant="secondary"
                size="sm"
                onClick={() => {
                  void openEditor();
                }}
                data-testid="diagram-edit-button"
                className="w-full justify-center"
              >
                <Pencil size={15} className="mr-2" />
                Edit diagram
              </Button>
            ) : (
              <a
                href={editorUrl}
                target="_blank"
                rel="noopener noreferrer"
                data-testid="diagram-editor-link"
                className="h-9 px-3 rounded-lg text-[13px] font-semibold border border-slate-200 dark:border-slate-700 text-slate-700 dark:text-slate-300 hover:border-brand-primary-border hover:text-brand-primary-hover inline-flex items-center gap-2 transition-colors w-full justify-center"
              >
                <ExternalLink size={15} />
                Open diagram editor
              </a>
            )}

            {diagram.status === 'ready' && (
              <button
                type="button"
                onClick={openAdvanced}
                className="w-full h-9 px-3 rounded-lg text-[13px] font-semibold text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 transition-colors"
              >
                Replace diagram…
              </button>
            )}

            {diagram.status === 'error' && (
              <button
                type="button"
                onClick={() => onReexported?.()}
                className="w-full h-9 px-3 rounded-lg text-[13px] font-semibold text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-700 transition-colors"
              >
                Try again
              </button>
            )}
          </div>

          <p className="text-xs font-normal text-slate-400">
            {diagram.status === 'pending'
              ? 'Approval unlocks when the diagram is ready.'
              : diagram.status === 'error'
                ? 'Approving proceeds without the diagram.'
                : 'Approving starts code generation for this design.'}
          </p>
        </div>
      </div>
    </Card>
  );

  const panelWithModal = (
    <>
      {panelCard}
      <DiagramEditModal
        isOpen={editorOpen}
        onClose={handleEditorClose}
        sessionId={sessionId}
        currentXml={diagram.xml ?? ''}
        editUrl={editUrl}
        onSaved={() => {
          savedRef.current = true;
          onReexported?.();
        }}
      />
    </>
  );

  if (embedded) {
    return <div className="w-full">{panelWithModal}</div>;
  }

  return (
    <motion.div
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: 'auto' }}
      exit={{ opacity: 0, height: 0 }}
      transition={{ type: 'spring', stiffness: 300, damping: 30 }}
      className="w-full overflow-hidden"
    >
      {panelWithModal}
    </motion.div>
  );
};

export default DesignReviewPanel;
