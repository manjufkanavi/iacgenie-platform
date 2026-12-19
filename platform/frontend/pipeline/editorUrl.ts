// SPDX-License-Identifier: MPL-2.0
/**
 * draw.io editor URL builder shared by the read-only preview iframe and the
 * BUG-5 edit modal. The `#R` fragment is raw-deflate + standard base64 of the
 * mxfile XML (the format draw.io's own URL loader expects).
 *
 * Read-only (preview):  ?splash=0&chrome=0&edit=_none&lightbox=1#R<frag>
 *   lightbox=1 selects draw.io's chromeless viewer (auto-fit + centre).
 * Editable (BUG 5):     ?splash=0&chrome=0&embed=1&proto=json#R<frag>
 *   proto=json switches the bundled editor into the JSON postMessage protocol:
 *   it posts {"event":"init"} on load and answers {"action":"export",
 *   "format":"xml"} with {"event":"export","format":"xml","xml":…}
 *   (semantics pinned from /app/public/drawio/js/app.min.js).
 *   embed=1 is MANDATORY alongside proto=json: the bundle's export/save
 *   paths are gated on "1"==urlParams.embed && "json"==urlParams.proto —
 *   without embed=1 the editor never posts init and never answers export
 *   (verified live against the running sidecar, 2026-12-19).
 *
 * Returns null when CompressionStream is missing (very old browsers) or the
 * XML is empty, so callers can fall back (XML view / paste textarea).
 */
export interface EditorUrlOptions {
  /** Editable editor (message bridge) instead of the chromeless viewer. */
  editable?: boolean;
}

export async function buildEditorUrl(
  xml: string,
  editorBase: string,
  options: EditorUrlOptions = {},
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
    const query = options.editable
      ? 'splash=0&chrome=0&embed=1&proto=json'
      : 'splash=0&chrome=0&edit=_none&lightbox=1';
    return `${base}/drawio/index.html?${query}#R${btoa(binary)}`;
  } catch {
    return null;
  }
}

export default buildEditorUrl;