import path from 'node:path';
import os from 'node:os';
import fs from 'node:fs';
import { defineConfig } from '@playwright/test';

/**
 * Resolve the artifact/output directory for E2E runs.
 *
 * Never relies on shell expansion: if GENIE_E2E_OUTPUT_DIR starts with '~',
 * it is expanded here via os.homedir(). Default lives under
 * ~/.hermes/cache/scratch/genie_e2e so screenshots/manifests survive even
 * when the run itself fails.
 */
function resolveOutputDir(): string {
  const configured: string | undefined = process.env.GENIE_E2E_OUTPUT_DIR;
  if (configured !== undefined && configured.length > 0) {
    return configured.startsWith('~') ? path.join(os.homedir(), configured.slice(1)) : configured;
  }
  return path.join(os.homedir(), '.hermes', 'cache', 'scratch', 'genie_e2e');
}

// storageState is applied ONLY when explicitly configured AND the JSON file
// actually exists on disk; otherwise the spec falls back to in-spec login.
const storageStatePath: string | undefined = process.env.GENIE_E2E_STORAGE_STATE;
const hasStorageState: boolean =
  storageStatePath !== undefined && storageStatePath.length > 0 && fs.existsSync(storageStatePath);

export default defineConfig({
  testDir: './tests/e2e',
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  timeout: Number(process.env.GENIE_E2E_TEST_TIMEOUT_MS ?? 900000),
  expect: { timeout: 15000 },
  outputDir: path.join(resolveOutputDir(), '_pw_artifacts'),
  use: {
    // docker-stack frontend is served on port 3002 by default.
    // For a local vite dev server instead, set GENIE_E2E_BASE_URL=http://localhost:5173
    baseURL: process.env.GENIE_E2E_BASE_URL ?? 'http://127.0.0.1:3002',
    viewport: { width: 1440, height: 900 },
    headless: true,
    screenshot: 'off',
    video: 'off',
    trace: 'off',
    ...(hasStorageState ? { storageState: storageStatePath } : {}),
  },
  projects: [
    {
      name: 'generator-screens',
      use: { browserName: 'chromium' as const },
    },
  ],
});
