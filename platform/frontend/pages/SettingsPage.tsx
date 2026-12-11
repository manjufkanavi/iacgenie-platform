// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import Button from '../ui/Button';
import Modal from '../ui/Modal';
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import useCurrentProject from '../hooks/useCurrentProject';
import SettingsPanel from './SettingsPanel';
import EditableProjectInfo from './EditableProjectInfo'
import TeamMemberForm from '../forms/TeamMemberForm';
import { projectService } from '../services/projectService';
import { toast } from 'react-hot-toast';
import { ShieldAlert, Sliders, Cloud, Puzzle, Settings, Brain, GitCommit, Users, FolderPlus, ServerCog, DatabaseBackup, Fingerprint, CreditCard, Code2, FileText, ShieldCheck } from 'lucide-react';
import RepoConfigPanel from '../settings/RepoConfigPanel';
import PageHeader from '../layout/PageHeader';
import ModelConfigPanel from './ModelConfigPanel';
import TeamMemberItem from '../list-items/TeamMemberItem';
import CloudCredentialsSettings from '../settings/CloudCredentialsSettings';
import IntegrationForm from '../forms/IntegrationForm';
import IntegrationItem from '../list-items/IntegrationItem';
import DangerZonePanel from '../settings/DangerZonePanel';
import CmSettingsPanel from '../settings/CmSettingsPanel';
import StateSettingsPanel from '../settings/StateSettingsPanel';
import IdpGroupMappingPanel from '../settings/IdpGroupMappingPanel';
// P2.1 - account-level surfaces folded in from the retired sidebar; the page
// bodies are reused whole (no rewrites) inside Settings tabs.
import BillingPage from './BillingPage';
import DeveloperSettingsPage from './DeveloperSettingsPage';
import AuditLogPage from './AuditLogPage';
import LicensePage from './LicensePage';
import { DEFAULT_SETTINGS_TAB, isKnownSettingsTab, settingsTabPath } from '../settings/settingsTabs';

// P2.1 — these tabs render existing page bodies that bring their OWN header
// (PageHeader/Breadcrumb or raw <h1>); SettingsPage suppresses its own
// PageHeader for exactly them so no surface shows two titles/nested h1s.
const EMBEDDED_ACCOUNT_TABS = new Set(['billing', 'developer', 'audit-log', 'license']);

const SettingsPage: React.FC = () => {
    const { currentProject, setProject } = useAppStore();
    const { projectId: activeId } = useCurrentProject();
    const projectId = activeId || '';

    // U1.6 — the active tab IS the URL: `/settings/<tab>`. Legacy entry points
    // (?tab=, ?section=, #hash) still resolve so old bookmarks keep working, and
    // an unknown/absent tab bounces to the first one with `replace` so Back stays sane.
    const navigate = useNavigate();
    const location = useLocation();
    const routeParams = useParams<{ tab?: string }>();
    const [searchParams] = useSearchParams();

    const urlTab = routeParams.tab ?? searchParams.get('tab') ?? searchParams.get('section');
    const legacyHashTab = typeof window !== 'undefined' ? window.location.hash.replace(/^#/, '') : '';
    // Only trust a path segment when we really are under /settings — otherwise an
    // unrelated route ending in "/project" would hijack the tab.
    const pathnameSegments = location.pathname.split('/').filter(Boolean);
    const pathnameTail =
      pathnameSegments[0] === 'settings' ? (pathnameSegments[1] ?? '') : '';

    const activeSection: string = useMemo(() => {
        if (isKnownSettingsTab(urlTab)) return urlTab;
        if (isKnownSettingsTab(legacyHashTab)) return legacyHashTab;
        if (isKnownSettingsTab(pathnameTail)) return pathnameTail;
        return DEFAULT_SETTINGS_TAB;
    }, [urlTab, legacyHashTab, pathnameTail]);

    useEffect(() => {
        // P1.2: when SPA navigation leaves /settings, the router location can
        // change while this component is still rendered (renderDashboardLayout
        // switches on the store's currentView, which may lag one commit). In
        // that window routeParams/searchParams read empty and normalizing
        // would bounce the user BACK to /settings/<tab>. Only normalize when
        // the router is actually still under /settings.
        if (!location.pathname.startsWith('/settings')) return;
        if (isKnownSettingsTab(urlTab)) return;
        navigate(settingsTabPath(DEFAULT_SETTINGS_TAB), { replace: true });
    }, [urlTab, navigate, location.pathname]);

    const goToSection = useCallback((tab: string) => {
        navigate(settingsTabPath(tab), { replace: true });
    }, [navigate]);

    // Fine-Tuning State
    const [maxRetries, setMaxRetries] = useState(3);
    const [temperature, setTemperature] = useState(0.2);
    const [llmSelection, setLlmSelection] = useState('gemini-1.5-pro');

    // Create Project Modal State
    const [isCreateModalOpen, setIsCreateModalOpen] = useState(false);
    const [newProjectName, setNewProjectName] = useState('');
    const [newProjectDescription, setNewProjectDescription] = useState('');
    const [isCreatingProject, setIsCreatingProject] = useState(false);

    const { hasProjectEditAccess } = useAppStore();

    const openCreateModal = () => {
        setNewProjectName('');
        setNewProjectDescription('');
        setIsCreateModalOpen(true);
    };

    const handleCreateProject = async () => {
        if (isCreatingProject) return;
        const trimmedName = newProjectName.trim();
        if (!trimmedName) {
            toast.error('Please enter a project name.');
            return;
        }
        setIsCreatingProject(true);
        try {
            const newProject = await projectService.createProject({
                name: trimmedName,
                description: newProjectDescription.trim() || undefined,
            });
            if (!newProject || !newProject.id) {
                throw new Error('Project was created but no valid project ID was returned from the server.');
            }
            // Update store: set as current project and add to projects list
            setProject(newProject);
            localStorage.setItem('currentProjectId', newProject.id);
            // Sync with useProjectStore
            useProjectStore.getState().setCurrentProjectId(newProject.id);
            // Update the projects array in the app store
            const storeState = useAppStore.getState();
            const updatedProjects = [...(storeState.projects || []).filter(p => p.id !== newProject.id), newProject];
            useAppStore.setState({ projects: updatedProjects });
            // Persist to localStorage
            localStorage.setItem('projects', JSON.stringify(updatedProjects));
            setIsCreateModalOpen(false);
            toast.success(`Project "${newProject.name}" created successfully!`);
        } catch (error: any) {
            toast.error(error.message || 'Failed to create project');
        } finally {
            setIsCreatingProject(false);
        }
    };

    // Inline nav items for sub-sections (no internal sidebar)

    const settingsNavItems = [
        { id: 'project', label: 'Project Info', icon: <Settings className="w-5 h-5" /> },
        { id: 'model-config', label: 'AI Models', icon: <Brain className="w-5 h-5" /> },
        { id: 'git', label: 'Git Repositories', icon: <GitCommit className="w-5 h-5" /> },
        { id: 'team', label: 'Team Members', icon: <Users className="w-5 h-5" /> },
        { id: 'tuning', label: 'Agent Tuning', icon: <Sliders className="w-5 h-5" /> },
        { id: 'cloud-credentials', label: 'Cloud Credentials', icon: <Cloud className="w-5 h-5" /> },
        { id: 'integrations', label: 'Integrations', icon: <Puzzle className="w-5 h-5" /> },
        // F8.7 — IdP group → role mapping (federation configuration).
        { id: 'sso', label: 'SSO', icon: <Fingerprint className="w-5 h-5" /> },
        // F2.2 — remote state + OpenBao KEKs (where state lives, how it is sealed).
        { id: 'state', label: 'State & Encryption', icon: <DatabaseBackup className="w-5 h-5" /> },
        // P2.1 — account-level surfaces folded in from the retired sidebar.
        { id: 'billing', label: 'Billing', icon: <CreditCard className="w-5 h-5" /> },
        { id: 'developer', label: 'Developer API', icon: <Code2 className="w-5 h-5" /> },
        { id: 'audit-log', label: 'Audit Log', icon: <FileText className="w-5 h-5" /> },
        { id: 'license', label: 'Licensing', icon: <ShieldCheck className="w-5 h-5" /> },
        // F1.5 — configuration management (tool choice + repository binding).
        { id: 'cm', label: 'Configuration Management', icon: <ServerCog className="w-5 h-5" /> },
        // U1.5/U1.6 — destructive project actions live HERE and nowhere else.
        { id: 'advanced', label: 'Advanced', icon: <ShieldAlert className="w-5 h-5" /> },
    ];

    const renderSection = () => {
        switch (activeSection) {
            case 'project':
                return (
                    <div className="space-y-6">
                        {currentProject ? (
                            hasProjectEditAccess(currentProject.id) ? <EditableProjectInfo /> : (
                                <div className="text-center py-8">
                                    <p className="text-red-500 font-semibold">You do not have permission to edit this project. Only owners and admins can modify project info.</p>
                                    <EditableProjectInfo readOnly={true} onChange={() => {}} />
                                </div>
                            )
                        ) : (
                            <div className="flex flex-col items-center justify-center py-12">
                                <div className="w-16 h-16 rounded-2xl bg-gradient-to-br from-brand-primary/10 to-red-500/10 flex items-center justify-center mb-4">
                                    <FolderPlus className="w-8 h-8 text-brand-primary" />
                                </div>
                                <h3 className="text-lg font-bold text-slate-800 dark:text-slate-100 mb-2">No Project Yet</h3>
                                <p className="text-slate-500 dark:text-slate-400 mb-6 text-center max-w-sm">Create your first project to start generating and managing infrastructure as code.</p>
                                <Button
                                    onClick={openCreateModal}
                                    className="flex items-center gap-2"
                                >
                                    <FolderPlus className="w-4 h-4" />
                                    Create Project
                                </Button>
                            </div>
                        )}
                    </div>
                );

            case 'model-config':
                return <ModelConfigPanel />;

            case 'git':
                return <RepoConfigPanel />;

            case 'team':
                return (
                    <SettingsPanel
                        section="teamMembers"
                        title="Team Members"
                        subtitle="Manage team member access and permissions for this project."
                        icon={<Users className="w-5 h-5" />}
                        renderForm={(onSubmit, onCancel, initialData, isSubmitting) => (
                            <TeamMemberForm
                                onSubmit={onSubmit}
                                onCancel={onCancel}
                                initialData={initialData}
                                isSubmitting={isSubmitting}
                            />
                        )}
                        renderListItem={(item, onEdit, onDelete) => (
                            <TeamMemberItem
                                item={item}
                                onEdit={onEdit}
                                onDelete={onDelete}
                            />
                        )}
                    />
                );

            case 'tuning':
                return (
                    <div className="space-y-6" data-testid="settings-tuning-panel">
                        <div className="flex items-center gap-2 mb-4">
                            <Sliders className="w-5 h-5 text-brand-primary" />
                            <h2 className="text-lg font-bold text-slate-900 dark:text-slate-50">Generator Agent Tuning</h2>
                        </div>
                        <p className="text-sm text-slate-500 dark:text-slate-400 leading-relaxed">
                            Fine-tune the generative parameters and threshold policies of the Iacgenie Orchestrator Agent.
                        </p>

                        <div className="grid grid-cols-1 md:grid-cols-2 gap-6 mt-4">
                            {/* LLM Selection */}
                            <div className="flex flex-col gap-2">
                                <label className="text-xs font-semibold text-slate-500 dark:text-slate-400 uppercase">Primary Generator LLM</label>
                                <select
                                    value={llmSelection}
                                    onChange={(e) => setLlmSelection(e.target.value)}
                                    className="p-3 border border-slate-200 dark:border-slate-600 rounded-xl bg-white focus:outline-none focus:ring-2 focus:ring-brand-primary font-semibold"
                                >
                                    <option value="gemini-1.5-pro">Gemini 1.5 Pro (Recommended)</option>
                                    <option value="gemini-1.5-flash">Gemini 1.5 Flash (Ultra Fast)</option>
                                    <option value="claude-3.5-sonnet">Claude 3.5 Sonnet</option>
                                    <option value="gpt-4o">GPT-4o</option>
                                </select>
                            </div>

                            {/* Max Retries */}
                            <div className="flex flex-col gap-2">
                                <label className="text-xs font-semibold text-slate-500 dark:text-slate-400 uppercase">Retry Policy Threshold</label>
                                <input
                                    type="number"
                                    min={1}
                                    max={10}
                                    value={maxRetries}
                                    onChange={(e) => setMaxRetries(Number(e.target.value))}
                                    className="p-3 border border-slate-200 dark:border-slate-600 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-primary font-semibold"
                                />
                            </div>
                        </div>

                        {/* Sliders for Temperature */}
                        <div className="flex flex-col gap-2 mt-4">
                            <div className="flex justify-between items-center">
                                <label className="text-xs font-semibold text-slate-500 dark:text-slate-400 uppercase">Agent Core Temperature</label>
                                <span className="text-sm font-extrabold text-brand-primary">{temperature}</span>
                            </div>
                            <input
                                type="range"
                                min={0.0}
                                max={1.0}
                                step={0.05}
                                value={temperature}
                                onChange={(e) => setTemperature(Number(e.target.value))}
                                className="w-full h-2 bg-slate-100 dark:bg-slate-700/50 rounded-lg appearance-none cursor-pointer accent-brand-primary"
                            />
                            <div className="flex justify-between text-[10px] font-bold text-slate-400 dark:text-slate-500 uppercase mt-1">
                                <span>Precise & Strict</span>
                                <span>Creative & Broad</span>
                            </div>
                        </div>

                        <div className="pt-4 border-t border-slate-100 dark:border-slate-600 flex justify-end">
                            <button
                                onClick={async () => {
                                    if (!projectId) { toast.error('No project selected'); return; }
                                    try {
                                        await projectService.updateProject(projectId, {
                                            tuningConfig: { maxRetries, temperature, llmSelection }
                                        } as any);
                                        toast.success('Agent fine-tuning preferences saved successfully!');
                                    } catch (error: any) {
                                        toast.error(error.message || 'Failed to save tuning configuration');
                                    }
                                }}
                                className="px-5 py-2.5 bg-gradient-to-r from-brand-primary to-red-500 text-white rounded-xl text-xs font-extrabold uppercase tracking-wider hover:from-brand-primary/90 hover:to-red-600 transition shadow-md"
                            >
                                Save Tuning Configurations
                            </button>
                        </div>
                    </div>
                );

            case 'cloud-credentials':
                return <CloudCredentialsSettings />;

            // F8.7 — SSO: the admin-configurable IdP group -> role mapping.
            case 'sso':
                return <IdpGroupMappingPanel />;

            case 'state':
                return <StateSettingsPanel projectId={projectId} />;

            case 'cm':
                return <CmSettingsPanel projectId={projectId} />;

            case 'advanced':
                return (
                    <DangerZonePanel
                        projectId={projectId}
                        projectName={currentProject?.name}
                        disabled={!projectId}
                    />
                );

            case 'integrations':
                return (
                    <SettingsPanel
                        section="integrations"
                        title="Integrations"
                        subtitle="Connect external services and tools to your project."
                        icon={<Puzzle className="w-5 h-5" />}
                        renderForm={(onSubmit, onCancel, initialData, isSubmitting) => (
                            <IntegrationForm
                                onSubmit={onSubmit}
                                onCancel={onCancel}
                                initialData={initialData}
                                isSubmitting={isSubmitting}
                            />
                        )}
                        renderListItem={(item, onEdit, onDelete) => (
                            <IntegrationItem
                                item={item}
                                onEdit={onEdit}
                                onDelete={onDelete}
                            />
                        )}
                    />
                );

            // P2.1 — embedded account surfaces: reuse the existing page bodies whole.
            case 'billing':
                return <BillingPage />;

            case 'developer':
                return <DeveloperSettingsPage />;

            case 'audit-log':
                return <AuditLogPage />;

            case 'license':
                return <LicensePage />;

            default:
                return null;
        }
    };

    const sectionTitleMap: Record<string, string> = {
        'project': 'Project Information',
        'model-config': 'Model Configuration',
        'git': 'Git Repository',
        'team': 'Team Access',
        'tuning': 'Agent Tuning parameters',
        'cloud-credentials': 'Cloud Credentials',
        'integrations': 'Integrations',
        'sso': 'Single Sign-On',
        'state': 'State & Encryption',
        'billing': 'Billing',
        'developer': 'Developer API',
        'audit-log': 'Audit Log',
        'license': 'Licensing',
        'cm': 'Configuration Management',
        'advanced': 'Advanced'
    };

    const sectionSubtitleMap: Record<string, string> = {
        'project': 'Manage project name and description.',
        'model-config': currentProject ? 'Configure AI models for code generation.' : 'Create a project first to configure models.',
        'git': currentProject ? 'Connect to your source control.' : 'Create a project first to connect Git repositories.',
        'team': currentProject ? 'Manage who can access this project.' : 'Create a project first to manage team access.',
        'tuning': 'Tune retry policy rates, LLM preferences, and model settings.',
        'cloud-credentials': currentProject ? 'Manage cloud provider credentials.' : 'Create a project first to manage cloud credentials.',
        'integrations': currentProject ? 'Connect external services and tools.' : 'Create a project first to manage integrations.',
        'sso': 'Map identity-provider groups to suggested roles.',
        'state': currentProject ? 'Inspect where this project\'s state lives and whether it is encrypted.' : 'Create a project first to inspect its state.',
        'billing': 'Plans, invoices and usage-based billing.',
        'developer': 'API keys and webhook credentials.',
        'audit-log': 'A record of who changed what, and when.',
        'license': 'Instance binding and offline activation.',
        'cm': currentProject ? 'Choose a configuration tool and bind its repository.' : 'Create a project first to configure management.',
        'advanced': 'Rarely-used and irreversible project actions.'
    };

    return (
        <div className="space-y-6" data-testid="settings-page">
            {/* Harmonized Page Header with Breadcrumbs — suppressed for the
                embedded account tabs, which carry their own headers. */}
            {!EMBEDDED_ACCOUNT_TABS.has(activeSection) && (
                <PageHeader 
                    title={sectionTitleMap[activeSection] || 'Project Settings'} 
                    subtitle={sectionSubtitleMap[activeSection] || 'Manage your project configuration.'} 
                />
            )}

            {/* Premium Glassmorphic Navigation Tabs */}
            <div className="bg-white/60 backdrop-blur-md border border-slate-200/50 dark:border-slate-600/50 rounded-2xl p-1.5 shadow-sm">
                <nav className="flex gap-1.5 overflow-x-auto scrollbar-none" data-testid="settings-nav-tabs" role="tablist" aria-label="Settings sections">
                    {settingsNavItems.map((item) => {
                        const isActive = activeSection === item.id;
                        return (
                            <button
                                key={item.id}
                                role="tab"
                                aria-selected={isActive}
                                aria-controls="settings-tab-panel"
                                onClick={() => goToSection(item.id)}
                                onKeyDown={(e) => {
                                    const indices = settingsNavItems.map(i => i.id);
                                    const currentIndex = indices.indexOf(item.id);
                                    if (e.key === 'ArrowRight') {
                                        e.preventDefault();
                                        goToSection(settingsNavItems[(currentIndex + 1) % indices.length].id);
                                    } else if (e.key === 'ArrowLeft') {
                                        e.preventDefault();
                                        goToSection(settingsNavItems[(currentIndex - 1 + indices.length) % indices.length].id);
                                    }
                                }}
                                className={`flex items-center gap-2 px-4 py-2.5 text-sm font-semibold rounded-xl transition-all duration-300 whitespace-nowrap ${
                                    isActive
                                        ? 'bg-gradient-to-r from-brand-primary/10 to-red-500/10 text-brand-primary border border-brand-primary/20 shadow-sm'
                                        : 'border border-transparent text-slate-500 dark:text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-50/50 dark:hover:bg-slate-700/50'
                                }`}
                                data-testid={`settings-nav-${item.id}`}
                            >
                                <span className={`w-5 h-5 flex items-center justify-center transition-transform duration-300 ${isActive ? 'scale-110' : ''}`}>{item.icon}</span>
                                {item.label}
                            </button>
                        );
                    })}
                </nav>
            </div>

            {/* Section Content */}
            <div id="settings-tab-panel" role="tabpanel" aria-label={`${sectionTitleMap[activeSection]} settings`} data-testid="settings-tab-panel">
            {renderSection()}
            </div>

            {/* Create Project Modal — house ui/Modal primitive (U1.10): focus trap,
                ESC, backdrop dismissal and focus return come from the primitive. */}
            <Modal
                isOpen={isCreateModalOpen}
                onClose={() => !isCreatingProject && setIsCreateModalOpen(false)}
                title="Create New Project"
                subtitle="Set up your infrastructure project"
                icon={
                    <div className="w-10 h-10 rounded-xl bg-gradient-to-br from-brand-primary to-red-500 flex items-center justify-center shadow-md">
                        <FolderPlus className="w-5 h-5 text-white" />
                    </div>
                }
                size="lg"
                closeOnBackdrop={!isCreatingProject}
                initialFocusSelector="#new-project-name"
                data-testid="create-project-modal"
            >
                <div className="space-y-5">
                    <div>
                        <label htmlFor="new-project-name" className="block text-sm font-semibold text-slate-700 dark:text-slate-200 mb-1.5">
                            Project Name <span className="text-red-500">*</span>
                        </label>
                        <input
                            id="new-project-name"
                            type="text"
                            value={newProjectName}
                            onChange={e => setNewProjectName(e.target.value)}
                            onKeyDown={e => e.key === 'Enter' && !isCreatingProject && handleCreateProject()}
                            placeholder="e.g. Production AWS Infrastructure"
                            disabled={isCreatingProject}
                            className="w-full min-h-[44px] px-4 py-3 rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-700/50 text-slate-900 dark:text-slate-50 placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-brand-primary/40 focus:border-brand-primary transition text-sm"
                        />
                    </div>
                    <div>
                        <label htmlFor="new-project-description" className="block text-sm font-semibold text-slate-700 dark:text-slate-200 mb-1.5">
                            Purpose / Description
                            <span className="ml-2 text-xs font-normal text-slate-400">(optional)</span>
                        </label>
                        <textarea
                            id="new-project-description"
                            value={newProjectDescription}
                            onChange={e => setNewProjectDescription(e.target.value)}
                            placeholder="What is this project for? e.g. Manages all Terraform configurations for our production VPC..."
                            rows={3}
                            disabled={isCreatingProject}
                            className="w-full px-4 py-3 rounded-xl border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-700/50 text-slate-900 dark:text-slate-50 placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-brand-primary/40 focus:border-brand-primary transition text-sm resize-none"
                        />
                    </div>
                </div>

                {/* Actions */}
                <div className="mt-7 flex flex-col-reverse gap-3 sm:flex-row sm:justify-end">
                    <Button
                        variant="secondary"
                        onClick={() => setIsCreateModalOpen(false)}
                        disabled={isCreatingProject}
                        className="min-h-[44px]"
                    >
                        Cancel
                    </Button>
                    <button
                        type="button"
                        onClick={handleCreateProject}
                        disabled={isCreatingProject || !newProjectName.trim()}
                        className="min-h-[44px] px-6 py-2.5 bg-gradient-to-r from-brand-primary to-red-500 text-white rounded-xl text-sm font-bold hover:from-brand-primary/90 hover:to-red-600 transition shadow-md disabled:opacity-50 disabled:cursor-not-allowed flex items-center justify-center gap-2"
                    >
                        {isCreatingProject ? (
                            <>
                                <svg className="animate-spin w-4 h-4" viewBox="0 0 24 24" fill="none">
                                    <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                                    <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8z" />
                                </svg>
                                Creating...
                            </>
                        ) : (
                            <>
                                <FolderPlus className="w-4 h-4" />
                                Create Project
                            </>
                        )}
                    </button>
                </div>
            </Modal>
        </div>
    );
};

export default SettingsPage;
