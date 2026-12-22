// SPDX-License-Identifier: MPL-2.0
/**
 * T1 (pure derivation core) — the sketch's trackState/dirBadge/prereq logic
 * as tested pure TypeScript over the EXISTING catalog. No React, no stage
 * data duplication: everything derives from constants/stagePipelines.ts +
 * constants/trackHandoffs.ts.
 */
import { describe, expect, it } from 'vitest';
import type { GeneratedFile } from '../types';
import { getPipeline, STAGE_PIPELINES } from '../constants/stagePipelines';
import { CROSS_TRACK_PREREQS } from '../constants/trackHandoffs';
import {
  attributeStageToTrack,
  deriveDirBadge,
  deriveDirectoryModel,
  deriveTrackState,
  type TrackStatesByStage,
} from '../ui/workspace/trackModel';

const ok = (id: string) => ({ [id]: { status: 'success' } });
const running = (id: string) => ({ [id]: { status: 'running', running: true } });

const f = (name: string, content = ''): GeneratedFile => ({ name, language: 'text', content });

/** Fresh workspace: nothing has run yet. */
const FRESH: TrackStatesByStage = {};

/** Ansible intra-track stages up to Check have succeeded; infra apply has not. */
const ANSIBLE_PRECHECKED: TrackStatesByStage = {
  ansible: { ...ok('syntax-check'), ...ok('lint'), ...ok('check') },
};

describe('deriveTrackState — OpenTofu track', () => {
  it('fresh model → action = Format (first runnable stage, no gate)', () => {
    const st = deriveTrackState('opentofu', getPipeline('opentofu'), FRESH);
    expect(st.kind).toBe('action');
    if (st.kind === 'action') {
      expect(st.stage.id).toBe('format');
      expect(st.gate).toBe(false);
    }
  });

  it('after format success → action = Init', () => {
    const st = deriveTrackState(
      'opentofu',
      getPipeline('opentofu'),
      { opentofu: ok('format') }
    );
    expect(st.kind).toBe('action');
    if (st.kind === 'action') expect(st.stage.id).toBe('init');
  });

  it('reports a running stage before computing the next action', () => {
    const st = deriveTrackState(
      'opentofu',
      getPipeline('opentofu'),
      { opentofu: { ...ok('format'), ...running('init') } }
    );
    expect(st.kind).toBe('running');
    if (st.kind === 'running') expect(st.stage.id).toBe('init');
  });

  it('apply is an action + gate once plan succeeded', () => {
    const st = deriveTrackState(
      'opentofu',
      getPipeline('opentofu'),
      {
        opentofu: {
          ...ok('format'),
          ...ok('init'),
          ...ok('validate'),
          ...ok('security'),
          ...ok('plan'),
        },
      }
    );
    expect(st.kind).toBe('action');
    if (st.kind === 'action') {
      expect(st.stage.id).toBe('apply');
      expect(st.gate).toBe(true);
    }
  });

  it('done only when every runnable stage succeeded', () => {
    const allDone: TrackStatesByStage = {
      opentofu: {
        ...ok('format'),
        ...ok('init'),
        ...ok('validate'),
        ...ok('security'),
        ...ok('plan'),
        ...ok('apply'),
      },
    };
    expect(deriveTrackState('opentofu', getPipeline('opentofu'), allDone).kind).toBe('done');
  });
});

describe('deriveTrackState — cross-track handoffs (ansible)', () => {
  it('fresh ansible track still starts at Syntax check (no cross prereq on it)', () => {
    const st = deriveTrackState('ansible', getPipeline('ansible'), FRESH);
    expect(st.kind).toBe('action');
    if (st.kind === 'action') expect(st.stage.id).toBe('syntax-check');
  });

  it('with intra-track prereqs met but tofu/ unapplied → waiting, missing "tofu/ apply"', () => {
    const st = deriveTrackState('ansible', getPipeline('ansible'), ANSIBLE_PRECHECKED);
    expect(st.kind).toBe('waiting');
    if (st.kind === 'waiting') {
      expect(st.stage.id).toBe('deploy');
      expect(st.missing).toEqual(['tofu/ apply']);
    }
  });

  it('after tofu apply success → deploy becomes action + gate', () => {
    const st = deriveTrackState(
      'ansible',
      getPipeline('ansible'),
      {
        ...ANSIBLE_PRECHECKED,
        opentofu: {
          ...ok('format'),
          ...ok('init'),
          ...ok('validate'),
          ...ok('security'),
          ...ok('plan'),
          ...ok('apply'),
        },
      }
    );
    expect(st.kind).toBe('action');
    if (st.kind === 'action') {
      expect(st.stage.id).toBe('deploy');
      expect(st.gate).toBe(true);
    }
  });

  it('CROSS_TRACK_PREREQS is additive and keyed "<tool>:<stageId>"', () => {
    expect(CROSS_TRACK_PREREQS['ansible:deploy']).toEqual([
      { tool: 'opentofu', stageId: 'apply' },
    ]);
  });
});

describe('deriveTrackState — chef unavailable stages', () => {
  it("chef 'test' (unavailable) never blocks done", () => {
    const def = STAGE_PIPELINES.chef.find((s) => s.id === 'test');
    expect(def?.availability).toBe('unavailable');
    // converge's prerequisites deliberately skip Test — so cookstyle+converge
    // success IS a completed track even though Test can never report success.
    const st = deriveTrackState('chef', getPipeline('chef'), {
      chef: { ...ok('cookstyle'), ...ok('converge') },
    });
    expect(st.kind).toBe('done');
  });

  it('unavailable stage is never offered as the next action', () => {
    const st = deriveTrackState('chef', getPipeline('chef'), { chef: ok('cookstyle') });
    expect(st.kind).toBe('action');
    if (st.kind === 'action') expect(st.stage.id).toBe('converge');
  });
});

describe('deriveDirBadge — transitions ready → approve → done', () => {
  it('fresh infra track badge = ready', () => {
    const st = deriveTrackState('opentofu', getPipeline('opentofu'), FRESH);
    expect(deriveDirBadge(st)).toEqual({ cls: 'ready', txt: 'ready' });
  });

  it('gated apply pending → approve', () => {
    const st = deriveTrackState(
      'opentofu',
      getPipeline('opentofu'),
      {
        opentofu: {
          ...ok('format'),
          ...ok('init'),
          ...ok('validate'),
          ...ok('security'),
          ...ok('plan'),
        },
      }
    );
    expect(deriveDirBadge(st)).toEqual({ cls: 'gate', txt: 'approve' });
  });

  it('after apply → done', () => {
    const st = deriveTrackState('opentofu', getPipeline('opentofu'), {
      opentofu: {
        ...ok('format'),
        ...ok('init'),
        ...ok('validate'),
        ...ok('security'),
        ...ok('plan'),
        ...ok('apply'),
      },
    });
    expect(deriveDirBadge(st)).toEqual({ cls: 'done', txt: 'done' });
  });

  it('waiting badge = wait / running badge = running', () => {
    expect(deriveDirBadge(deriveTrackState('ansible', getPipeline('ansible'), ANSIBLE_PRECHECKED))).toEqual({
      cls: 'wait',
      txt: 'waiting',
    });
    const runningState = deriveTrackState('opentofu', getPipeline('opentofu'), {
      opentofu: running('format'),
    });
    expect(deriveDirBadge(runningState)).toEqual({ cls: 'ready', txt: 'running' });
  });
});

describe('deriveDirectoryModel — rules §3.4', () => {
  it('prefix grouping: known track dirs map to tracks, unknown → null', () => {
    const model = deriveDirectoryModel(
      [f('tofu/main.tf'), f('tofu/variables.tf'), f('ansible/site.yml'), f('other/README.md')],
      null
    );
    expect(model.map((d) => d.dir)).toEqual(['tofu/', 'ansible/', 'other/']);
    expect(model.map((d) => d.track)).toEqual(['opentofu', 'ansible', null]);
    expect(model[0].files).toHaveLength(2);
    expect(model[2].files[0].name).toBe('other/README.md');
  });

  it('flat-name synthesis (PRIMARY path): main.tf → tofu/, recipe.rb → chef/', () => {
    const model = deriveDirectoryModel(
      [f('main.tf'), f('versions.tf'), f('recipe.rb'), f('init.pp')],
      null
    );
    expect(model.map((d) => d.dir)).toEqual(['tofu/', 'chef/', 'puppet/']);
    expect(model[0].files.map((file) => file.name)).toEqual(['main.tf', 'versions.tf']);
    expect(model[0].track).toBe('opentofu');
    expect(model[1].track).toBe('chef');
    expect(model[2].track).toBe('puppet');
  });

  it('flat playbook + inventory synthesize ansible/ only when elected or sniffed', () => {
    // cmTool election pulls generic yml into the ansible lane.
    const elected = deriveDirectoryModel([f('site.yml', 'foo: bar')], 'ansible');
    expect(elected.map((d) => d.dir)).toEqual(['ansible/']);
    expect(elected[0].track).toBe('ansible');

    // Content sniff works without an election.
    const sniffed = deriveDirectoryModel(
      [f('site.yml', '- hosts: web\n  tasks:\n    - name: x\n      copy: src=a dest=b')],
      null
    );
    expect(sniffed[0].dir).toBe('ansible/');

    // Unmatched flat files fall to other/ with a null track.
    const unmatched = deriveDirectoryModel([f('notes.txt', 'hello')], null);
    expect(unmatched.map((d) => d.dir)).toEqual(['other/']);
    expect(unmatched[0].track).toBeNull();
  });

  it('prefixed and flat names of the same track merge into one directory', () => {
    const model = deriveDirectoryModel([f('tofu/main.tf'), f('versions.tf')], null);
    expect(model).toHaveLength(1);
    expect(model[0].dir).toBe('tofu/');
    expect(model[0].files.map((file) => file.name).sort()).toEqual(['tofu/main.tf', 'versions.tf']);
  });

  it("'none' cmTool behaves like no election", () => {
    const model = deriveDirectoryModel([f('site.yml', 'foo: bar')], 'none');
    expect(model[0].dir).toBe('other/');
    expect(model[0].track).toBeNull();
  });
});

describe('attributeStageToTrack — infra-first-wins', () => {
  it('shared id resolves to opentofu when a CM track also owns it', () => {
    // 'validate' exists in both the opentofu and puppet pipelines.
    expect(attributeStageToTrack('validate', 'puppet')).toBe('opentofu');
  });

  it('CM-only ids resolve to their track; unknown ids → null', () => {
    expect(attributeStageToTrack('deploy', 'ansible')).toBe('ansible');
    expect(attributeStageToTrack('converge', 'chef')).toBe('chef');
    expect(attributeStageToTrack('nope', 'ansible')).toBeNull();
  });

  it('without a CM election only infra stages are attributed', () => {
    expect(attributeStageToTrack('apply', null)).toBe('opentofu');
    expect(attributeStageToTrack('deploy', null)).toBeNull();
  });
});
