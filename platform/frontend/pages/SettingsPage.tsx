// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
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
import { Puzzle, Users, FolderPlus } from 'lucide-react';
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
import type { SettingsTabId } from '../settings/settingsTabs';
import SettingsSidebar from '../layout/SettingsSidebar';
import { SETTINGS_NAV_ITEMS } from '../layout/settingsNavItems';
import AgentTuningPanel from '../settings/AgentTuningPanel';
import { errorMessage } from '../settings/utils/errorMessage';

/**
 * UX overhaul — responsive nav strategy. >=768px renders the grouped sidebar,
 * below that the horizontal pill strip. Rendered CONDITIONALLY (not via
 * md:hidden CSS) so every `settings-nav-<id>` testid exists exactly once per
 * page — duplicated nodes would break both a11y semantics and the suites that
 * query those testids directly.
 */
function useIsDesktopLayout(): boolean {
    const [isDesktop, setIsDesktop] = useState(() => {
        if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return true;
        return window.matchMedia('(min-width: 768px)').matches;
    });
    useEffect(() => {
        if (typeof window.matchMedia !== 'function') return;
        const mql = window.matchMedia('(min-width: 768px)');
        const onChange = () => setIsDesktop(mql.matches);
        if (typeof mql.addEventListener === 'function') {
            mql.addEventListener('change', onChange);
            return () => mql.removeEventListener('change', onChange);
        }
        // Older Safari fallbacks.
        (mql as any).addListener?.(onChange);
        return () => (mql as any).removeListener?.(onChange);
    }, []);
    return isDesktop;
}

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

    // UX overhaul — the tuning FORM lives in settings/AgentTuningPanel now.
    // SettingsPage only tracks whether it holds unsaved edits (navigation
    // guard) plus the tab the user tried to open while it was dirty.
    const [tuningDirty, setTuningDirty] = useState(false);
    const [pendingTab, setPendingTab] = useState<SettingsTabId | null>(null);

    const isDesktop = useIsDesktopLayout();
    const mobileNavButtonRefs = useRef<Record<string, HTMLButtonElement | null>>({});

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
        // Unsaved-guard: leaving the tuning tab with unsaved edits asks first
        // instead of silently dropping the draft.
        if (tuningDirty && activeSection === 'tuning' && tab !== 'tuning') {
            setPendingTab(tab as SettingsTabId);
            return;
        }
        navigate(settingsTabPath(tab), { replace: true });
    }, [navigate, tuningDirty, activeSection]);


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
            toast.error(errorMessage(error, 'Failed to create project'));
        } finally {
            setIsCreatingProject(false);
        }
    };

    // Nav metadata (labels + icons) lives in layout/settingsNavItems.tsx so the
    // sidebar and the mobile strip share ONE source of truth.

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
                                <div className="w-16 h-16 rounded-2xl bg-brand-primary-subtle flex items-center justify-center mb-4">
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
                    <AgentTuningPanel
                        projectId={projectId}
                        tuningConfig={currentProject?.tuningConfig}
                        onDirtyChange={setTuningDirty}
                    />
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
        <div data-testid="settings-page">
            {/* Two-column shell: grouped sidebar (desktop) + content column. */}
            <div className="md:grid md:grid-cols-[224px_1fr] md:gap-6 md:items-start">
                {isDesktop && (
                    <SettingsSidebar activeTab={activeSection} onSelect={goToSection} />
                )}

                <div className="min-w-0 space-y-6">
                    {/* Harmonized Page Header with Breadcrumbs — suppressed for the
                        embedded account tabs, which carry their own headers. */}
                    {!EMBEDDED_ACCOUNT_TABS.has(activeSection) && (
                        <PageHeader 
                            title={sectionTitleMap[activeSection] || 'Project Settings'} 
                            subtitle={sectionSubtitleMap[activeSection] || 'Manage your project configuration.'} 
                        />
                    )}

                    {/* Mobile pill strip (<768px): edge-fade mask signals horizontal
                        scrolling (no more scrollbar-none), and the active item is
                        scrolled into view on selection. Flat tokens only. */}
                    {!isDesktop && (
                        <div className="relative bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-600 rounded-2xl p-1.5 shadow-sm">
                            <nav
                                className="flex gap-1.5 overflow-x-auto px-0.5"
                                style={{
                                    maskImage: 'linear-gradient(to right, transparent 0, black 16px, black calc(100% - 16px), transparent 100%)',
                                    WebkitMaskImage: 'linear-gradient(to right, transparent 0, black 16px, black calc(100% - 16px), transparent 100%)',
                                }}
                                data-testid="settings-nav-tabs"
                                role="tablist"
                                aria-label="Settings sections"
                            >
                                {SETTINGS_NAV_ITEMS.map((item) => {
                                    const isActive = activeSection === item.id;
                                    return (
                                        <button
                                            key={item.id}
                                            ref={(el) => { mobileNavButtonRefs.current[item.id] = el; }}
                                            role="tab"
                                            aria-selected={isActive}
                                            aria-controls="settings-tab-panel"
                                            onClick={() => goToSection(item.id)}
                                            onKeyDown={(e) => {
                                                const indices = SETTINGS_NAV_ITEMS.map((i) => i.id);
                                                const currentIndex = indices.indexOf(item.id);
                                                if (e.key === 'ArrowRight') {
                                                    e.preventDefault();
                                                    goToSection(SETTINGS_NAV_ITEMS[(currentIndex + 1) % indices.length].id);
                                                } else if (e.key === 'ArrowLeft') {
                                                    e.preventDefault();
                                                    goToSection(SETTINGS_NAV_ITEMS[(currentIndex - 1 + indices.length) % indices.length].id);
                                                }
                                            }}
                                            className={`flex items-center gap-2 px-4 py-2.5 text-sm font-medium rounded-xl transition-colors whitespace-nowrap ${
                                                isActive
                                                    ? 'bg-brand-primary-subtle text-brand-primary border border-brand-primary-border'
                                                    : 'border border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700/50'
                                            }`}
                                            data-testid={`settings-nav-${item.id}`}
                                        >
                                            <span className="w-5 h-5 flex items-center justify-center shrink-0" aria-hidden="true">{item.icon}</span>
                                            {item.label}
                                        </button>
                                    );
                                })}
                            </nav>
                        </div>
                    )}

                    {/* Section Content */}
                    <div id="settings-tab-panel" role="tabpanel" aria-label={`${sectionTitleMap[activeSection]} settings`} data-testid="settings-tab-panel">
                        {renderSection()}
                    </div>
                </div>
            </div>

            {/* UX overhaul — unsaved-tuning navigation guard. Clicking any OTHER
                nav item while Agent Tuning holds unsaved edits lands here first. */}
            <Modal
                isOpen={pendingTab !== null}
                onClose={() => setPendingTab(null)}
                title="Discard unsaved tuning changes?"
                subtitle="You edited the agent tuning settings but did not save them."
                size="sm"
            >
                <p className="text-sm text-slate-600 dark:text-slate-300">
                    Leaving this tab now drops your unsaved tuning edits. Save them first from the
                    tuning panel, or discard and continue.
                </p>
                <div className="mt-6 flex flex-col-reverse gap-3 sm:flex-row sm:justify-end">
                    <Button variant="secondary" onClick={() => setPendingTab(null)}>
                        Keep editing
                    </Button>
                    <button
                        type="button"
                        onClick={() => {
                            const target = pendingTab;
                            setTuningDirty(false);
                            setPendingTab(null);
                            if (target) navigate(settingsTabPath(target), { replace: true });
                        }}
                        className="min-h-[44px] px-6 py-2.5 bg-brand-primary hover:bg-brand-primary-active text-white rounded-xl text-sm font-semibold transition disabled:opacity-50 disabled:cursor-not-allowed"
                    >
                        Discard
                    </button>
                </div>
            </Modal>

            {/* Create Project Modal — house ui/Modal primitive (U1.10): focus trap,
                ESC, backdrop dismissal and focus return come from the primitive. */}
            <Modal
                isOpen={isCreateModalOpen}
                onClose={() => !isCreatingProject && setIsCreateModalOpen(false)}
                title="Create New Project"
                subtitle="Set up your infrastructure project"
                icon={
                    <div className="w-10 h-10 rounded-xl bg-brand-primary-subtle flex items-center justify-center">
                        <FolderPlus className="w-5 h-5 text-brand-primary" />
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
                        className="min-h-[44px] px-6 py-2.5 bg-brand-primary hover:bg-brand-primary-active text-white rounded-xl text-sm font-semibold transition disabled:opacity-50 disabled:cursor-not-allowed flex items-center justify-center gap-2"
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
