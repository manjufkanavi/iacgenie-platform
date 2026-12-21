// SPDX-License-Identifier: MPL-2.0
/**
 * stagePipelines.test.ts — catalog completeness (card T2).
 */
import { describe, expect, it } from 'vitest';
import {
  STAGE_PIPELINES,
  getPipeline,
  resolvePipeline,
} from './stagePipelines';
import type { ToolId } from './stagePipelines';
import {
  BACKEND_STAGE,
  FRONTEND_STAGE,
  STAGE_ORDER,
} from '../hooks/useTofuStages';

const ALL_TOOLS: ToolId[] = ['opentofu', 'ansible', 'chef', 'puppet'];

describe('STAGE_PIPELINES catalog', () => {
  it('carries all 4 tool pipelines', () => {
    for (const tool of ALL_TOOLS) {
      expect(STAGE_PIPELINES[tool], `${tool} pipeline missing`).toBeDefined();
      expect(getPipeline(tool)).toBe(STAGE_PIPELINES[tool]);
    }
  });

  it('opentofu ids are exactly STAGE_ORDER from useTofuStages', () => {
    const ids = STAGE_PIPELINES.opentofu.map((stage) => stage.id);
    expect(ids).toStrictEqual([...STAGE_ORDER]);
  });

  it('opentofu backendStage map is bijective with BACKEND_STAGE / FRONTEND_STAGE', () => {
    const catalogMap: Record<string, string> = {};
    for (const stage of STAGE_PIPELINES.opentofu) {
      catalogMap[stage.id] = stage.backendStage ?? stage.id;
    }
    // forward: frontend id -> backend stage
    for (const frontendId of Object.keys(BACKEND_STAGE)) {
      expect(catalogMap[frontendId]).toBe(BACKEND_STAGE[frontendId as keyof typeof BACKEND_STAGE]);
    }
    // reverse: backend stage -> frontend id (bijection, no collisions)
    const inverse = new Map<string, string>();
    for (const [frontendId, backendStage] of Object.entries(catalogMap)) {
      expect(inverse.has(backendStage), `duplicate backend stage ${backendStage}`).toBe(false);
      inverse.set(backendStage, frontendId);
    }
    expect(inverse.size).toBe(Object.keys(FRONTEND_STAGE).length);
    for (const [backendStage, frontendId] of Object.entries(FRONTEND_STAGE)) {
      expect(inverse.get(backendStage)).toBe(frontendId);
    }
  });

  it('every StageDef has non-empty label/cmd/glyph/detail, unique ids, valid prereqs', () => {
    for (const tool of ALL_TOOLS) {
      const pipeline = STAGE_PIPELINES[tool];
      const ids = new Set<string>();
      for (const stage of pipeline) {
        expect(stage.label.trim(), `${tool}/${stage.id} label`).not.toBe('');
        expect(stage.cmd.trim(), `${tool}/${stage.id} cmd`).not.toBe('');
        expect(stage.glyph.trim(), `${tool}/${stage.id} glyph`).not.toBe('');
        expect(stage.detail.trim(), `${tool}/${stage.id} detail`).not.toBe('');
        expect(stage.tool).toBe(tool);
        expect(ids.has(stage.id), `${tool}/${stage.id} duplicated`).toBe(false);
        ids.add(stage.id);
        for (const prereq of stage.prerequisites) {
          expect(
            ids.has(prereq) || pipeline.some((s) => s.id === prereq),
            `${tool}/${stage.id} prerequisite ${prereq} outside pipeline`
          ).toBe(true);
        }
      }
    }
  });

  it('simFlag only on terminal deploy-ish stages; requiresApproval iff simFlag-terminal', () => {
    const terminalish: Record<ToolId, string[]> = {
      opentofu: ['apply'],
      ansible: ['deploy'],
      chef: ['converge'],
      puppet: ['apply'],
    };
    for (const tool of ALL_TOOLS) {
      const pipeline = STAGE_PIPELINES[tool];
      const last = pipeline[pipeline.length - 1];
      for (const stage of pipeline) {
        const isTerminalDeploy = terminalish[tool].includes(stage.id);
        expect(Boolean(stage.simFlag), `${tool}/${stage.id} simFlag`).toBe(isTerminalDeploy);
        expect(Boolean(stage.requiresApproval), `${tool}/${stage.id} approval`).toBe(isTerminalDeploy);
        if (isTerminalDeploy) {
          // terminal: nothing downstream may depend on... well, it must be last
          expect(stage.id).toBe(last.id);
        }
      }
    }
  });

  it('chef honesty: test stage unavailable with verbatim note; converge skips it', () => {
    const chef = STAGE_PIPELINES.chef;
    const test = chef.find((s) => s.id === 'test');
    const converge = chef.find((s) => s.id === 'converge');
    expect(test).toBeDefined();
    expect(test!.availability).toBe('unavailable');
    expect((test!.availabilityNote ?? '').trim()).not.toBe('');
    expect(converge).toBeDefined();
    expect(converge!.prerequisites).not.toContain('test');
    expect(converge!.prerequisites).toContain('cookstyle');
  });
});

describe('resolvePipeline', () => {
  it('none/null/undefined/bogus → infra track only', () => {
    for (const value of ['none', null, undefined, 'bogus', '']) {
      const tracks = resolvePipeline(value);
      expect(tracks).toHaveLength(1);
      expect(tracks[0].tool).toBe('opentofu');
      expect(tracks[0].stages).toBe(STAGE_PIPELINES.opentofu);
    }
  });

  it('ansible/chef/puppet → infra + the matching CM track', () => {
    for (const tool of ['ansible', 'chef', 'puppet'] as const) {
      const tracks = resolvePipeline(tool);
      expect(tracks).toHaveLength(2);
      expect(tracks[0].tool).toBe('opentofu');
      expect(tracks[1].tool).toBe(tool);
      expect(tracks[1].stages).toBe(STAGE_PIPELINES[tool]);
    }
  });
});
