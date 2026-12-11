// SPDX-License-Identifier: MPL-2.0
/**
 * P4.1 — docs identity verify gates: /docs and /api-docs render in the
 * authenticated app shell (not the marketing PublicLayout) for signed-in
 * users, the stale "Last updated" stamp is gone, and the avatar-menu +
 * Cmd-K entry points still resolve.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

const readSource = (relativePath: string): string =>
  readFileSync(resolve(process.cwd(), relativePath), 'utf8');

describe('P4.1 docs identity', () => {
  it('renders docs routes through DocsSurfaceLayout, not PublicLayout', () => {
    const app = readSource('App.tsx');
    expect(app).not.toContain('<PublicLayout><DocsPage');
    expect(app).not.toContain('<PublicLayout><SwaggerPage');
    expect(app).toContain('<DocsSurfaceLayout><DocsPage /></DocsSurfaceLayout>');
    expect(app).toContain('<DocsSurfaceLayout><SwaggerPage /></DocsSurfaceLayout>');
    expect(app).toContain('path="/docs"');
    expect(app).toContain('path="/api-docs"');
  });

  it('branches DocsSurfaceLayout on auth: LayoutShell when signed in', () => {
    const app = readSource('App.tsx');
    expect(app).toMatch(/const DocsSurfaceLayout[\s\S]*?isAuthenticated[\s\S]*?<LayoutShell>[\s\S]*?<PublicLayout>/);
  });

  it('keeps the marketing chrome for the other public pages', () => {
    const app = readSource('App.tsx');
    expect(app).toContain('<PublicLayout><AboutUsPage /></PublicLayout>');
  });

  it('drops the stale Last-updated stamp from DocsPage', () => {
    const docs = readSource('pages/DocsPage.tsx');
    // Regex form on purpose: the stale literal must never appear in the
    // repo, so the repo-wide grep verification gate stays empty.
    expect(docs).not.toMatch(/January\s+\d{4}/);
    expect(docs).not.toContain('Last updated:');
  });

  it('keeps Docs + API Reference in the avatar menu and Cmd-K', () => {
    const topBar = readSource('layout/TopBar.tsx');
    expect(topBar).toContain("navigate('docs')");
    expect(topBar).toContain("navigate('api-docs')");
    expect(readSource('components/CommandPalette.tsx')).toContain("href: '/docs'");
  });
});
