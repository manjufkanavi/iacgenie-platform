// SPDX-License-Identifier: MPL-2.0
/**
 * T1 (pure derivation core) — lane classification extracted VERBATIM from
 * FileTree.tsx so the track model (ui/workspace/trackModel.ts) can reuse the
 * exact same bucketing heuristics without importing React component code.
 * Behavior-identical by construction: FileTree now imports these symbols and
 * tests/FileTree.lanes.test.tsx pins the unchanged bucketing behavior.
 */
import type { GeneratedFile } from '../../types';
import type { ToolId } from '../../constants/stagePipelines';

/** Lane ids mirror ToolId from constants/stagePipelines.ts (read-only truth), plus a neutral fallback. */
export type LaneId = ToolId | 'other';

export const LANE_ORDER: LaneId[] = ['opentofu', 'ansible', 'chef', 'puppet'];

export const extensionOf = (name: string): string => name.split('.').pop()?.toLowerCase() ?? '';

/**
 * Bucket a generated file into its lane. Heuristics deliberately mirror the
 * app's existing CM classification (ui/monaco-themes.ts getLanguageFromExtension
 * / resolveLanguage): .tf/.tfvars → hcl/opentofu, .rb → Chef, .pp → Puppet,
 * yml/yaml playbooks are sniffed by content (hosts:/tasks:/- name:/- hosts:)
 * OR by the elected cmTool ('ansible'); inventory-style .ini files join the
 * Ansible lane. Unmatched files fall to the neutral 'other' lane.
 */
export const classifyFileToLane = (file: GeneratedFile, cmTool: string | null): LaneId => {
  const ext = extensionOf(file.name);
  if (ext === 'tf' || ext === 'tfvars') return 'opentofu';
  if (ext === 'rb') return 'chef';
  if (ext === 'pp') return 'puppet';
  const baseName = file.name.split('/').pop()?.toLowerCase() ?? '';
  if (ext === 'yml' || ext === 'yaml') {
    // Same playbook content sniff used by resolveLanguage (ui/monaco-themes.ts).
    const looksLikePlaybook = /(^|\n)\s*(hosts:|tasks:|- name:|- hosts:)/.test(file.content ?? '');
    if (looksLikePlaybook || cmTool === 'ansible') return 'ansible';
  }
  if (ext === 'ini' && (baseName.startsWith('inventory') || baseName === 'hosts')) return 'ansible';
  return 'other';
};

/**
 * FileTree's grouped-mode bucket loop, extracted verbatim. Lives here so
 * FileTree.tsx carries no classification logic of its own (single source of
 * truth shared with the pure track model).
 */
export const bucketFilesByLane = (
  files: GeneratedFile[],
  cmTool: string | null
): Record<LaneId, GeneratedFile[]> => {
  const buckets: Record<LaneId, GeneratedFile[]> = {
    opentofu: [],
    ansible: [],
    chef: [],
    puppet: [],
    other: [],
  };
  files.forEach((file) => {
    buckets[classifyFileToLane(file, cmTool)].push(file);
  });
  return buckets;
};
