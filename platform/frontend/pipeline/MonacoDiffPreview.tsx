// SPDX-License-Identifier: MPL-2.0
/**
 * MonacoDiffPreview — controlled diff editor for the repair review modal (VFY-1.4).
 *
 * Why not @monaco-editor/react's <DiffEditor>: it re-creates the underlying
 * text models whenever the original/modified props change and disposes them in
 * an order that trips monaco's "TextModel got disposed before DiffEditorWidget
 * model got reset" race — which fired on every repair re-probe (snapshot walk
 * flips the diffs null -> list -> null -> list).
 *
 * This component instead keeps ONE model pair for the editor's lifetime and
 * updates values via setValue(), and tears down in the safe order
 * (widget first, models after) on unmount. No model churn, no race.
 */
import React, { useEffect, useRef } from 'react';
import * as monaco from 'monaco-editor';

export interface MonacoDiffPreviewProps {
  original: string;
  modified: string;
  /** Monaco language id (custom-registered 'hcl' included). */
  language: string;
  /** Global monaco theme name — the app defines iacgenieHclDark/Light. */
  theme?: string;
  height?: string;
}

const MonacoDiffPreview: React.FC<MonacoDiffPreviewProps> = ({
  original,
  modified,
  language,
  theme,
  height = '320px',
}) => {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const editorRef = useRef<monaco.editor.IDiffEditor | null>(null);
  const modelsRef = useRef<{
    original: monaco.editor.ITextModel | null;
    modified: monaco.editor.ITextModel | null;
  }>({ original: null, modified: null });

  // Mount the diff editor exactly once; models are bound by the effect below.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return undefined;
    const editor = monaco.editor.createDiffEditor(container, {
      readOnly: true,
      renderSideBySide: true,
      fontSize: 12,
      lineHeight: 18,
      minimap: { enabled: false },
      scrollBeyondLastLine: false,
      wordWrap: 'on',
      automaticLayout: true,
    });
    editorRef.current = editor;
    return () => {
      // Safe-order teardown: widget first, models afterwards.
      editorRef.current = null;
      try {
        editor.dispose();
      } catch (err) {
        console.debug('[diff-preview] editor dispose failed:', err);
      }
      const { original: om, modified: mm } = modelsRef.current;
      modelsRef.current = { original: null, modified: null };
      try {
        om?.dispose();
      } catch (err) {
        console.debug('[diff-preview] original model dispose failed:', err);
      }
      try {
        mm?.dispose();
      } catch (err) {
        console.debug('[diff-preview] modified model dispose failed:', err);
      }
    };
  }, []);

  // Bind (or re-bind on language change — a model's language is immutable) a
  // SINGLE model pair. Value updates deliberately flow through setValue below
  // so props churn never disposes/re-creates models.
  useEffect(() => {
    const editor = editorRef.current;
    if (!editor) return undefined;
    modelsRef.current.original?.dispose();
    modelsRef.current.modified?.dispose();
    const om = monaco.editor.createModel(original, language);
    const mm = monaco.editor.createModel(modified, language);
    modelsRef.current = { original: om, modified: mm };
    editor.setModel({ original: om, modified: mm });
    return undefined;
    // Values deliberately sync via the setValue effect below, not via re-binding.
  }, [language]);

  // Stable-model value updates: no re-creation, no dispose race.
  useEffect(() => {
    const { original: om, modified: mm } = modelsRef.current;
    if (om && om.getValue() !== original) om.setValue(original);
    if (mm && mm.getValue() !== modified) mm.setValue(modified);
  }, [original, modified]);

  // Theme follows the app (global monaco theme, same mechanism the panel's
  // <Editor theme=...> uses). Wrapped defensively: a theme name the host has
  // not defined must never break the preview.
  useEffect(() => {
    if (!theme) return;
    try {
      monaco.editor.setTheme(theme);
    } catch (err) {
      console.debug('[diff-preview] setTheme failed:', err);
    }
  }, [theme]);

  return (
    <div
      ref={containerRef}
      data-testid="monaco-diff-preview"
      style={{ height, width: '100%' }}
    />
  );
};

export default MonacoDiffPreview;