// SPDX-License-Identifier: MPL-2.0
/** BUG 5 — deterministic diagram diff unit coverage (pure functions). */
import { describe, expect, it } from 'vitest';
import { diffDiagrams } from '../pipeline/diagramDiff';

const OLD_XML = `<mxfile><diagram><mxGraphModel><root>
  <mxCell id="v1" value="Web Server" vertex="1" parent="0"/>
  <mxCell id="v2" value="Database" vertex="1" parent="0"/>
  <mxCell id="e1" style="edgeStyle=orthogonalEdgeStyle;" edge="1" source="v1" target="v2" parent="0"/>
</root></mxGraphModel></diagram></mxfile>`;

describe('diffDiagrams', () => {
  it('detects added vertices by id', () => {
    const next = OLD_XML.replace('</root>', '<mxCell id="v3" value="Cache" vertex="1" parent="0"/></root>');
    const diff = diffDiagrams(OLD_XML, next);
    expect(diff.added).toEqual(['Cache']);
    expect(diff.removed).toEqual([]);
    expect(diff.renamed).toEqual([]);
  });

  it('detects removed vertices and edge count deltas', () => {
    const next = OLD_XML
      .replace('<mxCell id="v2" value="Database" vertex="1" parent="0"/>', '')
      .replace('<mxCell id="e1" style="edgeStyle=orthogonalEdgeStyle;" edge="1" source="v1" target="v2" parent="0"/>', '');
    const diff = diffDiagrams(OLD_XML, next);
    expect(diff.removed).toEqual(['Database']);
    expect(diff.edgesRemoved).toBe(1);
    expect(diff.edgesAdded).toBe(0);
  });

  it('detects renames (same id, changed label) and strips HTML from labels', () => {
    // XML attribute values must entity-encode markup (jsdom's XML parser
    // rejects a raw "<"); the parser decodes it back, exercising stripHtml.
    const next = OLD_XML.replace('value="Database"', 'value="&lt;b&gt;Primary DB&lt;/b&gt;"');
    const diff = diffDiagrams(OLD_XML, next);
    expect(diff.renamed).toEqual([{ from: 'Database', to: 'Primary DB' }]);
  });

  it('flags unparseable input instead of throwing', () => {
    expect(diffDiagrams(OLD_XML, 'not xml at all {{{').unparseable).toBe(true);
    expect(diffDiagrams(null, OLD_XML).unparseable).toBe(true);
  });

  it('reports zeros for identical documents', () => {
    const diff = diffDiagrams(OLD_XML, OLD_XML);
    expect(diff).toMatchObject({ added: [], removed: [], renamed: [], edgesAdded: 0, edgesRemoved: 0 });
    expect(diff.unparseable).toBeUndefined();
  });
});