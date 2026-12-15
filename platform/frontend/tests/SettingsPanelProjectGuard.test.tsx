// SPDX-License-Identifier: MPL-2.0
/**
 * ST-10 regression: the settings surfaces must never ship a stand-in project id.
 *
 * Precedent: tests/ModelConfigWizardProjectGuard.test.tsx — a SOURCE-LEVEL suite.
 * The behaviour under test is the absence of fake-id fallbacks (`|| 'default-project'`)
 * that would silently convert "no project selected" into server-side permission or
 * not-found errors; all three surfaces already render an honest "No Project Selected"
 * guard screen, so these fallbacks were unreachable dead code and are now deleted.
 */
import fs from 'node:fs';
import path from 'node:path';

import { describe, expect, it } from 'vitest';

const SETTINGS_PANEL = fs.readFileSync(path.resolve(__dirname, '../SettingsPanel.tsx'), 'utf8');
const USE_APP_STORE = fs.readFileSync(path.resolve(__dirname, '../store/useAppStore.ts'), 'utf8');
const GENERATOR_UI = fs.readFileSync(path.resolve(__dirname, '../GeneratorUI.tsx'), 'utf8');

describe('ST-10 — no stand-in project ids in settings surfaces', () => {
    it.each([
        ['SettingsPanel', SETTINGS_PANEL],
        ['useAppStore', USE_APP_STORE],
        ['GeneratorUI', GENERATOR_UI],
    ])('%s ships no stand-in project id', (_name, src) => {
        expect(src).not.toContain("'default-project'");
        expect(src).not.toMatch(/\|\|\s*'[^']*project[^']*'/i);
    });

    it('SettingsPanel keeps its no-project screen', () => {
        expect(SETTINGS_PANEL).toContain('No Project Selected');
    });
});
