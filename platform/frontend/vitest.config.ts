// SPDX-License-Identifier: MPL-2.0
import path from 'node:path';
import fs from 'node:fs';
import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

/**
 * Pure-FALLBACK twin of vite.config.ts's `fix-imports-resolver`.
 *
 * Several modules sit at the frontend root but import siblings relatively
 * (e.g. `store/useAppStore.ts` -> `./types`, `./constants.ts`). Those specifiers
 * only resolve through the build's custom resolver, so the REAL root
 * `GeneratorUI.tsx` is otherwise unloadable under vitest.
 *
 * This plugin deliberately refuses to touch anything that already resolves: it
 * walks up to three parent directories ONLY when the plain relative path has no
 * file on disk. Existing suites therefore behave byte-for-byte as before.
 */
function parentDirectoryFallbackResolver() {
  const CANDIDATE_SUFFIXES = ['', '.ts', '.tsx', '/index.ts', '/index.tsx'];

  const findOnDisk = (specifierWithoutQuery: string, fromDir: string): string | null => {
    const base = path.resolve(fromDir, specifierWithoutQuery);
    for (const suffix of CANDIDATE_SUFFIXES) {
      const candidate = `${base}${suffix}`;
      if (candidate.includes(`${path.sep}node_modules${path.sep}`)) continue;
      try {
        if (fs.statSync(candidate).isFile()) return candidate;
      } catch {
        // Missing candidate - keep looking.
      }
    }
    return null;
  };

  return {
    name: 'gt3-parent-directory-fallback-resolver',
    enforce: 'post' as const,
    resolveId(source: string, importer?: string) {
      if (!importer || importer.includes('node_modules')) return null;
      if (!source.startsWith('./') && !source.startsWith('../')) return null;

      const specifier = source.split('?')[0];
      const importerDir = path.dirname(importer);

      // Never shadow a resolution that already works.
      if (findOnDisk(specifier, importerDir)) return null;

      for (let depth = 1; depth <= 3; depth += 1) {
        const walked = path.resolve(path.join(importerDir, ...Array.from({ length: depth }, () => '..')));
        const hit = findOnDisk(specifier, walked);
        if (hit) return hit;
      }
      return null;
    },
  };
}

export default defineConfig({
  plugins: [react(), parentDirectoryFallbackResolver()],
  // Mirror vite.config.ts so `@/...` imports (used by ui/MonacoWorkspacePanel.tsx)
  // resolve identically under vitest as they do in the dev/build graph.
  resolve: {
    alias: {
      '@': path.resolve(__dirname, '.'),
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./tests/setup.ts'],
    exclude: ['tests/e2e/**', 'node_modules/**'],
    coverage: {
      provider: 'v8',
      reporter: ['text', 'lcov'],
    },
  },
})
