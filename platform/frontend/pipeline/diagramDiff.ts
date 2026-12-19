// SPDX-License-Identifier: MPL-2.0
/**
 * BUG 5 — deterministic client-side diff of two draw.io mxGraph XML documents.
 * Powers the "what changed" card rendered after a successful diagram re-export.
 * Vertex identity is the mxCell id; labels are the cell `value` attribute with
 * HTML stripped. Edges compare by id (count deltas reported). No LLM involved.
 */

export interface DiagramDiffSummary {
  /** Labels of vertices present in NEW but not OLD. */
  added: string[];
  /** Labels of vertices present in OLD but not NEW. */
  removed: string[];
  /** Same vertex id whose label changed. */
  renamed: Array<{ from: string; to: string }>;
  edgesAdded: number;
  edgesRemoved: number;
  /** True when either side could not be parsed — summary is withheld. */
  unparseable?: boolean;
}

interface ParsedCells {
  vertices: Map<string, string>;
  edges: Map<string, { source: string; target: string }>;
}

const stripHtml = (value: string): string =>
  value.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();

const parseCells = (xml: string): ParsedCells | null => {
  try {
    const doc = new DOMParser().parseFromString(xml, 'text/xml');
    if (doc.querySelector('parsererror')) return null;
    const cells = Array.from(doc.getElementsByTagName('mxCell'));
    if (cells.length === 0) {
      // Empty diagram is fine, but demand a plausible root element.
      const rootTag = doc.documentElement?.tagName ?? '';
      if (rootTag !== 'mxfile' && rootTag !== 'mxGraphModel') return null;
    }
    const vertices = new Map<string, string>();
    const edges = new Map<string, { source: string; target: string }>();
    cells.forEach((cell, index) => {
      const id = cell.getAttribute('id') || `@${index}`;
      const label = stripHtml(cell.getAttribute('value') || '') || id;
      if (cell.getAttribute('vertex') === '1') {
        vertices.set(id, label);
      } else if (cell.getAttribute('edge') === '1') {
        edges.set(id, {
          source: cell.getAttribute('source') || '',
          target: cell.getAttribute('target') || '',
        });
      }
    });
    return { vertices, edges };
  } catch {
    return null;
  }
};

export const diffDiagrams = (
  oldXml: string | null | undefined,
  newXml: string | null | undefined,
): DiagramDiffSummary => {
  const empty: DiagramDiffSummary = { added: [], removed: [], renamed: [], edgesAdded: 0, edgesRemoved: 0 };
  const before = oldXml && oldXml.trim() ? parseCells(oldXml) : null;
  const after = newXml && newXml.trim() ? parseCells(newXml) : null;
  if (!before || !after) {
    return { ...empty, unparseable: true };
  }
  const added: string[] = [];
  const removed: string[] = [];
  const renamed: Array<{ from: string; to: string }> = [];
  after.vertices.forEach((label, id) => {
    const previous = before.vertices.get(id);
    if (previous === undefined) added.push(label);
    else if (previous !== label) renamed.push({ from: previous, to: label });
  });
  before.vertices.forEach((prevLabel, id) => {
    if (!after.vertices.has(id)) removed.push(prevLabel);
  });
  let edgesAdded = 0;
  let edgesRemoved = 0;
  after.edges.forEach((_edge, id) => {
    if (!before.edges.has(id)) edgesAdded += 1;
  });
  before.edges.forEach((_edge, id) => {
    if (!after.edges.has(id)) edgesRemoved += 1;
  });
  return { added, removed, renamed, edgesAdded, edgesRemoved };
};

export default diffDiagrams;