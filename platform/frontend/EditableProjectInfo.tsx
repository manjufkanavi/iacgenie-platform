// SPDX-License-Identifier: MPL-2.0
import React, { useState, useEffect } from 'react';
import Button from './ui/Button';
import EditableField from './ui/EditableField';
import { useAppStore } from './store/useAppStore';
import toast from 'react-hot-toast';
import { ICONS } from './icons';
import { useProjectStore } from './store/useProjectStore';
import EnvironmentModeSelector from './settings/EnvironmentModeSelector';
import { usePipelineStore } from './store/usePipelineStore';

interface EditableProjectInfoProps {
  readOnly?: boolean;
  onChange?: () => void;
}
const EditableProjectInfo: React.FC<EditableProjectInfoProps> = ({ readOnly = false }) => {
  const { currentProject: appProject, hasProjectEditAccess, deploymentMode, setDeploymentMode } = useAppStore();
  const projectId = appProject?.id;
  const {
    currentProject,
    isLoading,
    isSaving,
    error,
    updateProject,
    setCurrentProjectId,
    clearError,
  } = useProjectStore();
  const activePipeline = usePipelineStore((s) => s.activePipeline);

  const [isEditing, setIsEditing] = useState(false);
  const [formData, setFormData] = useState({ name: '', description: '' });
  const [originalData, setOriginalData] = useState({ name: '', description: '' });
  const [hydrated, setHydrated] = useState(false);

  // Hydrate project info from store on mount and when projectId changes
  useEffect(() => {
    if (!projectId) return;
    setCurrentProjectId(projectId).then(() => setHydrated(true));
  }, [projectId, setCurrentProjectId]);

  // Sync form state with store
  useEffect(() => {
    if (currentProject) {
      setFormData({ name: currentProject.name || '', description: currentProject.description || '' });
      setOriginalData({ name: currentProject.name || '', description: currentProject.description || '' });
    }
  }, [currentProject]);

  // Show error toast if error in store
  useEffect(() => {
    if (error) {
      toast.error(error);
      clearError();
    }
  }, [error, clearError]);

  if (!projectId) {
    return (
      <div className="text-center py-8">
        <p className="text-slate-500 dark:text-slate-400 mb-4">No project selected</p>
        <p className="text-sm text-slate-500 dark:text-slate-400">Please create a project first</p>
      </div>
    );
  }

  if (!hasProjectEditAccess(projectId)) {
    return (
      <div className="text-center py-8">
        <p className="text-red-500 font-semibold">You do not have permission to edit this project. Only owners and admins can modify project info.</p>
        <EditableField label="Project Name" value={formData.name} isEditing={false} type="text" id="project-name" onChange={() => {}} />
        <EditableField label="Description" value={formData.description} isEditing={false} type="textarea" id="project-description" onChange={() => {}} />
      </div>
    );
  }

  if (readOnly) {
    return (
      <div className="space-y-6">
        <EditableField label="Project Name" value={formData.name} isEditing={false} type="text" id="project-name" onChange={() => {}} />
        <EditableField label="Description" value={formData.description} isEditing={false} type="textarea" id="project-description" onChange={() => {}} />
      </div>
    );
  }

  const isModified = formData.name !== originalData.name || formData.description !== originalData.description;

  const handleEdit = () => setIsEditing(true);
  const handleCancel = () => {
    setFormData(originalData);
    setIsEditing(false);
  };

  const handleSave = async () => {
    if (!formData.name.trim()) {
      toast.error('Project name is required');
      return;
    }
    await updateProject({ name: formData.name, description: formData.description });
    setIsEditing(false);
  };

  if (!hydrated || isLoading) {
    return (
      <div className="flex items-center justify-center py-8">
        <span className="animate-spin mr-2"><ICONS.SPINNER size={16} className="animate-spin" /></span>
        <span className="text-slate-500 dark:text-slate-400">Loading project info...</span>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      {appProject?.status === 'archived' && (
        <span
          data-testid="project-archived-badge"
          className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-semibold bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-200"
        >
          Archived
        </span>
      )}
      <EditableField
        label="Project Name"
        value={formData.name}
        isEditing={isEditing}
        onChange={(value) => setFormData(prev => ({ ...prev, name: value }))}
        type="text"
        placeholder="Enter project name"
        required={true}
        id="project-name"
      />
      <EditableField
        label="Description"
        value={formData.description}
        isEditing={isEditing}
        onChange={(value) => setFormData(prev => ({ ...prev, description: value }))}
        type="textarea"
        textareaRows={3}
        placeholder="Enter project description"
        id="project-description"
      />
      {!isEditing && (
        <div className="border-t border-slate-200 dark:border-slate-600 pt-6 space-y-6">
          <div>
            <h3 className="text-sm font-bold text-slate-800 dark:text-slate-100 uppercase tracking-wider">
              Deployment Target
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-1 leading-relaxed">
              Select where your Infrastructure-as-Code will be applied.
            </p>
          </div>

          <EnvironmentModeSelector
            mode={deploymentMode}
            onModeChange={setDeploymentMode}
            disabled={activePipeline?.status === 'running'}
            persistenceNote={
              projectId
                ? 'Stored on the project — applies to everyone who opens it.'
                : 'Browser-local until a project is selected.'
            }
          />
        </div>
      )}

      <div className="flex justify-end pt-4 border-t border-slate-200 dark:border-slate-600 space-x-3">
        {!isEditing ? (
          <Button
            onClick={handleEdit}
            variant="secondary"
            className="flex items-center space-x-2 hover:bg-slate-100 dark:hover:bg-slate-700 transition-colors duration-200"
          >
            <span className="w-4 h-4"><ICONS.SETTINGS size={16} /></span>
            <span>Modify Project Info</span>
          </Button>
        ) : (
          <>
            <Button
              onClick={handleCancel}
              variant="secondary"
              disabled={isSaving}
              className="transition-all duration-200 hover:bg-slate-100 dark:hover:bg-slate-700"
            >
              Cancel
            </Button>
            <Button
              onClick={handleSave}
              variant="primary"
              disabled={isSaving || !isModified || !formData.name.trim()}
              className="flex items-center space-x-2 transition-all duration-200"
            >
              {isSaving ? (
                <>
                  <span className="w-4 h-4 animate-spin"><ICONS.SPINNER size={16} className="animate-spin" /></span>
                  <span>Saving...</span>
                </>
              ) : (
                <>
                  <span className="w-4 h-4"><ICONS.CHECK size={16} /></span>
                  <span>Save Changes</span>
                </>
              )}
            </Button>
          </>
        )}
      </div>
    </div>
  );
};

export default EditableProjectInfo; 