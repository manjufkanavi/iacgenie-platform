// SPDX-License-Identifier: MPL-2.0
/**
 * U1.3 — vocabulary governance.
 * The glossary is only worth anything if the copy actually obeys it, so these
 * assertions look at BOTH the constants and the sources that render them.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  CANONICAL_TERMS,
  GLOSSARY,
  TERMINOLOGY,
  normalizeTerminology,
} from '../constants/glossary';
import { resolveGlossaryTerm } from '../components/GlossaryTooltip';
import {
  MOBILE_NAV_ARIA_LABEL,
  NAV_ITEM_LABELS,
  SIDEBAR_ARIA_LABEL,
} from '../constants/navigation';

const readSource = (relativePath: string): string =>
  readFileSync(resolve(process.cwd(), relativePath), 'utf8');

const docsPageHasGlossary = (): boolean => {
  const docs = readSource('pages/DocsPage.tsx');
  return docs.includes("{ id: 'glossary', title: 'Glossary' }") && docs.includes('Object.entries(GLOSSARY)');
};

describe('constants/glossary', () => {
  it('defines every canonical term with a non-empty one-liner', () => {
    for (const term of CANONICAL_TERMS) {
      const definition = GLOSSARY[term];
      expect(definition, `${term} must have a definition`).toBeTruthy();
      expect(typeof definition).toBe('string');
      expect(definition!.trim().length).toBeGreaterThan(20);
    }
    expect(Object.keys(GLOSSARY).sort()).toEqual([...CANONICAL_TERMS].sort());
  });

  it('never maps an alias onto itself', () => {
    for (const [alias, canonical] of Object.entries(TERMINOLOGY)) {
      expect(alias).not.toBe(canonical);
      // Targets are canonical terms, their plurals, or qualified forms
      // ("Run Detail"). Anything else means the map drifted off-glossary.
      const allowedTargets = new Set<string>();
      for (const term of CANONICAL_TERMS) {
        allowedTargets.add(term);
        allowedTargets.add(`${term}s`);
      }
      const targetsCanonical =
        allowedTargets.has(canonical) ||
        CANONICAL_TERMS.some((term) => canonical.startsWith(`${term} `));
      expect(targetsCanonical, `${alias} -> ${canonical}`).toBe(true);
    }
  });

  it('rewrites legacy nouns in copy strings', () => {
    expect(normalizeTerminology('New Pipeline')).toBe('New Run');
    expect(normalizeTerminology('Workflows')).toBe('Runs');
    expect(normalizeTerminology('Pipeline Dashboard')).toBe('Runs');
    expect(normalizeTerminology('')).toBe('');
  });

  it('resolves aliases through the tooltip helper', () => {
    expect(resolveGlossaryTerm('Workflow')).toBe('Run');
    expect(resolveGlossaryTerm('Run')).toBe('Run');
    expect(resolveGlossaryTerm('Totally made up')).toBeNull();
  });
});

describe('navigation labels obey the glossary', () => {
  it('names the runs destination "Runs" (P2.1: sections are gone)', () => {
    expect(NAV_ITEM_LABELS.runs).toBe('Runs');
  });

  it('kills Workflow/Workspace synonyms from every user-facing label', () => {
    expect(Object.values(NAV_ITEM_LABELS).join(' ')).not.toMatch(/workflow|workspace/i);
    expect(SIDEBAR_ARIA_LABEL).not.toMatch(/workspace/i);
    expect(MOBILE_NAV_ARIA_LABEL).not.toMatch(/workspace/i);
  });

  it('uses the P2.1 canonical vocabulary for the six nav items', () => {
    expect(NAV_ITEM_LABELS.generator).toBe('Generate');
    expect(NAV_ITEM_LABELS.drift).toBe('Drift');
    expect(NAV_ITEM_LABELS.settings).toBe('Settings');
  });

  it('renders labels from the constants, not from hard-coded copy', () => {
    const sidebar = readSource('layout/Sidebar.tsx');
    // P2.1 — the sidebar is a flat list; collapsible sections are deleted.
    expect(sidebar).not.toContain('SIDEBAR_SECTION_LABELS');
    expect(sidebar).not.toContain('renderSectionHeader');
    expect(sidebar).not.toContain("'Workflows'");
    expect(sidebar).not.toContain("'Workspace'");
    expect(sidebar).toContain('aria-label={SIDEBAR_ARIA_LABEL}');

    const mobileNav = readSource('layout/MobileNav.tsx');
    expect(mobileNav).toContain('NAV_ITEM_LABELS.runs');
    expect(mobileNav).not.toContain("label: 'Pipelines'");

    const breadcrumb = readSource('layout/Breadcrumb.tsx');
    expect(breadcrumb).not.toContain("label: 'Pipelines'");
  });

  it('explains Run/Session/Generation where people actually filter and land empty', () => {
    const runsPage = readSource('pages/PipelineDashboardPage.tsx');
    expect(runsPage).toContain("<GlossaryTooltip term=\"Run\" />");
    expect(runsPage).toContain("<GlossaryTooltip term=\"Session\" />");
    // The empty state is the teachable moment — it must carry the tooltips.
    const emptyState = runsPage.slice(runsPage.indexOf('runs-empty-state'));
    expect(emptyState.slice(0, 900)).toContain('GlossaryTooltip');
    expect(docsPageHasGlossary()).toBe(true);
  });

  it('keeps ROUTES stable while renaming labels', () => {
    const sidebar = readSource('layout/Sidebar.tsx');
    // URL/view identifiers must survive the copy sweep untouched.
    expect(sidebar).toContain("navigate('pipeline-dashboard')");
    expect(readSource('App.tsx')).toContain("path=\"/pipelines\"");
  });
});
