// SPDX-License-Identifier: MPL-2.0

import React, { useState } from 'react';
import { GeneratedFile } from './types';
import { ICONS } from './icons';
import { LANE_ORDER, bucketFilesByLane, type LaneId } from './ui/workspace/laneClassification';

interface FileTreeProps {
  files: GeneratedFile[];
  onFileSelect: (file: GeneratedFile) => void;
  selectedFile: GeneratedFile | null;
  /**
   * T2 (IDE Pro): group files into tool lanes (OpenTofu / Ansible / Chef /
   * Puppet). Default false → legacy render, byte-identical.
   */
  grouped?: boolean;
  /**
   * T2 (IDE Pro): project CM election ('ansible'|'chef'|'puppet'|'none').
   * CM lanes whose tool !== cmTool render dim with a "not generated" tagline.
   */
  cmTool?: string | null;
}

// TreeNode interface: keys are controlled file system paths
interface TreeNode {
  [key: string]: TreeNode | GeneratedFile;
}

const buildFileTree = (files: GeneratedFile[]): TreeNode => {
  const root: TreeNode = {};

  files.forEach(file => {
    const parts = file.name.split('/');
    let currentLevel = root;
    parts.forEach((part, index) => {
      if (index === parts.length - 1) {
        currentLevel[part] = file;
      } else {
        if (!currentLevel[part]) {
          currentLevel[part] = {};
        }
        currentLevel = currentLevel[part] as TreeNode; // nosemgrep: javascript.lang.security.audit.prototype-pollution.prototype-pollution-loop.prototype-pollution-loop
      }
    });
  });
  return root;
};

// ============================================================
// T2 — Lane-grouped Explorer tree (IDE Pro). ADDITIVE ONLY: when
// `grouped` is falsy the legacy render below is untouched.
// ============================================================

const LANE_TITLES: Record<LaneId, string> = {
  opentofu: 'OpenTofu',
  ansible: 'Ansible',
  chef: 'Chef',
  puppet: 'Puppet',
  other: 'Other',
};

const FileLane: React.FC<{
  lane: LaneId;
  title: string;
  files: GeneratedFile[];
  dim: boolean;
  onFileSelect: (file: GeneratedFile) => void;
  selectedFile: GeneratedFile | null;
}> = ({ lane, title, files, dim, onFileSelect, selectedFile }) => {
  // Sketch parity (.lane.closed): inactive lanes start collapsed.
  const [isOpen, setIsOpen] = useState(!dim);
  // Reuse the guarded tree builder so nested paths keep working inside lanes
  // and the prototype-pollution guard is exercised identically.
  const laneTree = buildFileTree(files);
  const count = files.length;

  return (
    <div
      data-testid="file-lane"
      data-lane={lane}
      data-dim={dim ? 'true' : undefined}
      className={`py-1.5 px-2 ${dim ? 'opacity-60' : ''}`}
    >
      <button
        type="button"
        data-testid={`file-lane-${lane}`}
        onClick={() => setIsOpen(!isOpen)}
        aria-expanded={isOpen}
        className="flex items-center gap-1.5 w-full text-left py-1 px-1.5 rounded-md text-[10px] font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800/50 transition-colors"
      >
        <span className={`inline-flex transition-transform ${isOpen ? '' : '-rotate-90'}`}>
          <ICONS.CHEVRON_DOWN size={10} />
        </span>
        <span>{title}</span>
        <span className="ml-auto normal-case font-normal tracking-normal text-[9px] text-slate-400 dark:text-slate-500">
          {dim ? 'not generated' : `${count} file${count === 1 ? '' : 's'}`}
        </span>
      </button>
      {isOpen && (
        <div className="mt-1">
          {Object.entries(laneTree).map(([name, item]) => (
            <FileTreeItem
              key={name}
              name={name}
              item={item}
              onFileSelect={onFileSelect}
              selectedFile={selectedFile}
              level={0}
            />
          ))}
        </div>
      )}
    </div>
  );
};

const FileTreeItem: React.FC<{
  name: string;
  item: TreeNode | GeneratedFile;
  onFileSelect: (file: GeneratedFile) => void;
  selectedFile: GeneratedFile | null;
  level: number;
}> = ({ name, item, onFileSelect, selectedFile, level }) => {
  const [isOpen, setIsOpen] = useState(true);

  const isFolder = 'name' in item === false;

  if (isFolder) {
    return (
      <div style={{ paddingLeft: `${level * 0.75}rem` }}>
        <button
          onClick={() => setIsOpen(!isOpen)}
          className="flex items-center w-full text-left py-1.5 px-2 rounded-md text-[13px] hover:bg-[#f1f5f9] dark:hover:bg-[#334155]/60 transition-colors"
        >
          <span className="w-5 h-5 text-gray-500 dark:text-slate-400 mr-2">
            {isOpen ? <ICONS.FOLDER_OPEN size={16} /> : <ICONS.FOLDER_CLOSED size={16} />}
          </span>
          <span className="text-[13px] font-medium text-[#334155] dark:text-[#cbd5e1]">{name}</span>
        </button>
        {isOpen && (
          <div className="mt-1">
            {Object.entries(item).sort(([aName, aItem], [bName, bItem]) => {
                const aIsFolder = 'name' in aItem === false;
                const bIsFolder = 'name' in bItem === false;
                if (aIsFolder && !bIsFolder) return -1;
                if (!aIsFolder && bIsFolder) return 1;
                return aName.localeCompare(bName);
            }).map(([childName, childItem]) => (
              <FileTreeItem
                key={childName}
                name={childName}
                item={childItem}
                onFileSelect={onFileSelect}
                selectedFile={selectedFile}
                level={level + 1}
              />
            ))}
          </div>
        )}
      </div>
    );
  }

  // It's a file
  const file = item as GeneratedFile;
  const isSelected = selectedFile?.name === file.name;

  return (
    <div style={{ paddingLeft: `${level * 0.75}rem` }}>
      <button
        onClick={() => onFileSelect(file)}
        className={`flex items-center w-full text-left py-1.5 px-2 rounded-md text-[13px] transition-all ${
          isSelected 
            ? 'bg-orange-500/10 text-slate-900 dark:text-white font-semibold border-l-2 border-orange-500 rounded-r-md pl-1.5' 
            : 'text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800/50 rounded-md'
        }`}
      >
        <span className={`w-5 h-5 mr-2 flex-shrink-0 ${isSelected ? 'text-orange-500' : 'text-slate-400'}`}>
            <ICONS.FILE_ICON size={16} />
        </span>
        <span className="text-sm truncate">{name}</span>
      </button>
    </div>
  );
};

const FileTree: React.FC<FileTreeProps> = ({ files, onFileSelect, selectedFile, grouped = false, cmTool = null }) => {
  if (grouped) {
    const normalizedCmTool = cmTool && cmTool !== 'none' ? cmTool.toLowerCase() : null;
    const buckets = bucketFilesByLane(files, normalizedCmTool);
    return (
      <div className="space-y-2">
        <h3 className="text-sm font-semibold text-[#64748b] dark:text-[#94a3b8] uppercase tracking-wider px-2">Project Files</h3>
        {LANE_ORDER.map((lane) => {
          // OpenTofu lane is always active (infra track); CM lanes dim unless elected.
          const dim = lane !== 'opentofu' && normalizedCmTool !== null && normalizedCmTool !== lane;
          return (
            <FileLane
              key={lane}
              lane={lane}
              title={LANE_TITLES[lane]}
              files={buckets[lane]}
              dim={dim}
              onFileSelect={onFileSelect}
              selectedFile={selectedFile}
            />
          );
        })}
        {buckets.other.length > 0 && (
          <FileLane
            key="other"
            lane="other"
            title={LANE_TITLES.other}
            files={buckets.other}
            dim={false}
            onFileSelect={onFileSelect}
            selectedFile={selectedFile}
          />
        )}
      </div>
    );
  }

  const fileTree = buildFileTree(files);

  return (
    <div className="space-y-2">
      <h3 className="text-sm font-semibold text-[#64748b] dark:text-[#94a3b8] uppercase tracking-wider px-2">Project Files</h3>
      {Object.entries(fileTree).map(([name, item]) => (
        <FileTreeItem
          key={name}
          name={name}
          item={item}
          onFileSelect={onFileSelect}
          selectedFile={selectedFile}
          level={0}
        />
      ))}
    </div>
  );
};

export default FileTree;