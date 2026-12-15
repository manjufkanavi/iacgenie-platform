// SPDX-License-Identifier: MPL-2.0
import React, { useState, useRef, useEffect } from 'react';
import { useAppStore } from '../store/useAppStore';
import { projectDisplayNames } from '../utils/projectDisplay';
import { ChevronDown, Folder, Plus } from 'lucide-react';
import { motion } from 'framer-motion';
import { EASE_OUT } from '../lib/motion';

const ProjectDropdown: React.FC = () => {
  const { projects, currentProject, setCurrentProjectId, listProjects, navigate } = useAppStore();
  const [isOpen, setIsOpen] = useState(false);
  const dropdownRef = useRef<HTMLDivElement>(null);

  // P0.5: legacy duplicate rows render as "<name> · <4hex>" so the dropdown is
  // self-disambiguating; selection stays id-based (never the display name).
  const displayNames = projectDisplayNames(projects);

  useEffect(() => {
    listProjects();
  }, []);

  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(event.target as Node)) {
        setIsOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  const handleSelect = async (projectId: string) => {
    try {
      await setCurrentProjectId(projectId);
      setIsOpen(false);
    } catch (err) {
      console.error(err);
    }
  };

  return (
    <div className="relative" ref={dropdownRef}>
      <button
        onClick={() => setIsOpen(!isOpen)}
        data-testid="top-bar-project-dropdown"
        className="flex items-center gap-2 px-3 py-1.5 rounded-lg border border-transparent hover:border-slate-300 dark:hover:border-slate-500 hover:bg-gray-50 dark:hover:bg-slate-700 transition-all text-sm font-medium text-gray-700 dark:text-slate-200 bg-white dark:bg-slate-900 max-md:min-h-[44px]"
      >
        <Folder className="h-4 w-4 text-brand-primary" />
        <span className="max-w-[220px] truncate" title={currentProject ? displayNames.get(currentProject.id) ?? currentProject.name : undefined}>
          {currentProject ? displayNames.get(currentProject.id) ?? currentProject.name : 'Select Project'}
        </span>
        <ChevronDown className={`h-4 w-4 text-gray-400 dark:text-slate-500 transition-transform ${isOpen ? 'rotate-180' : ''}`} />
      </button>

      {isOpen && (
        <motion.div
          initial={{ opacity: 0, scale: 0.96 }}
          animate={{ opacity: 1, scale: 1 }}
          transition={{ duration: 0.15, ease: EASE_OUT }}
          style={{ transformOrigin: 'top left' }}
          className="absolute left-0 mt-2 w-64 rounded-xl border border-gray-150 dark:border-slate-700 bg-white dark:bg-slate-800 shadow-xl z-55 overflow-hidden py-1"
          role="menu"
        >
          <div className="px-3 py-2 text-xs font-semibold text-gray-400 dark:text-slate-500 border-b border-gray-100 dark:border-slate-700">
            Projects
          </div>
          <div className="max-h-60 overflow-y-auto">
            {projects.map((project) => (
              <button
                key={project.id}
                onClick={() => handleSelect(project.id)}
                role="menuitem"
                data-testid={`project-option-${project.id}`}
                title={displayNames.get(project.id) ?? project.name}
                className={`w-full flex items-center justify-between px-4 py-2.5 text-sm text-left transition-colors ${
                  project.id === currentProject?.id
                    ? 'bg-brand-primary/10 text-brand-primary font-semibold'
                    : 'text-gray-700 dark:text-slate-200 hover:bg-gray-50 dark:hover:bg-slate-700'
                }`}
              >
                <span className="truncate">{displayNames.get(project.id) ?? project.name}</span>
                {project.id === currentProject?.id && (
                  <span className="h-1.5 w-1.5 rounded-full bg-brand-primary" />
                )}
              </button>
            ))}
            {projects.length === 0 && (
              <div className="px-4 py-3 text-xs text-gray-400 dark:text-slate-500 italic text-center">
                No projects yet
              </div>
            )}
          </div>
          <div className="border-t border-gray-100 dark:border-slate-700 mt-1 pt-1 bg-gray-50 dark:bg-slate-700/30">
            <button
              onClick={() => {
                setIsOpen(false);
                navigate('settings'); // Settings has project creation
              }}
              className="w-full flex items-center gap-2 px-4 py-2.5 text-sm text-gray-600 dark:text-slate-400 hover:text-gray-900 dark:hover:text-slate-100 transition-colors"
            >
              <Plus className="h-4 w-4 text-gray-400 dark:text-slate-500" />
              <span>Create New Project</span>
            </button>
          </div>
        </motion.div>
      )}
    </div>
  );
};

export default ProjectDropdown;
