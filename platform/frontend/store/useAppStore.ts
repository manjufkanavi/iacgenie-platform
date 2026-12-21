// SPDX-License-Identifier: MPL-2.0
import { create } from 'zustand';
import { CloudProvider, View, DeploymentMode } from './types';
import { AVAILABLE_MODELS } from './constants.ts';
import { LLMCompletionResponse } from './types';

// @ts-ignore -- resolves at runtime/vite; the repo's alternate tsc pass cannot
// resolve node packages (see the identical pre-existing error for useProjectStore).
import toast from 'react-hot-toast';
import { projectService } from '../services/projectService';
import { orgService, type Organization } from '../services/orgService';
import { useProjectStore } from './useProjectStore';
import { localAuthService } from '../services/localAuthService';
import { usePipelineStore } from './usePipelineStore';
import { useAuthStore } from './useAuthStore';
import { fetchUsageAnalytics } from '../services/analyticsService';
import { sortByUpdatedDesc } from '../utils/projectDisplay';
import { navigateInternal } from '../lib/routerBridge';
export interface ModelConfig {
    id: string;
    userId: string;
    projectId: string;
    provider: string;
    model_name: string;
    model?: string;
    base_url: string;
    max_tokens: number;
    temperature: number;
    timeout: number;
    retry_attempts: number;
    retry_delay: number;
    headers: Record<string, string>;
    metadata: Record<string, any>;
    secure: boolean;
    createdAt: string;
    updatedAt: string;
}

export interface TestResult {
    success: boolean;
    message: string;
    provider: string;
    model_name: string;
    request: any;
    response: any;
    status_code: number | null;
}

export interface User {
    name: string;
    email: string;
    avatarUrl: string;
    uid?: string;
    roles?: {
        global: string;
        projects: Record<string, string>;
    };
}

export interface AuthProviderConfig {
    id: string;
    name: string;
    enabled: boolean;
}

export interface AuthConfig {
    providers: AuthProviderConfig[];
    samlEnabled: boolean;
    googleEnabled: boolean;
    githubEnabled: boolean;
    localEnabled: boolean;
}

export interface Project {
    id: string;
    name: string;
    description: string;
    // P0.5: raw API rows carry these (postgres_adapter returns them); declared
    // here so the store can sort via utils/projectDisplay.sortByUpdatedDesc.
    created_at?: string;
    updated_at?: string;
    // UX overhaul: agent tuning settings persisted with the project so the
    // tuning panel can hydrate instead of reseeding hardcoded defaults.
    tuningConfig?: { maxRetries?: number; temperature?: number; llmSelection?: string };
    // Lifecycle status (active|inactive|archived) — raw API rows carry it.
    status?: string;
    // ST-3: server-side deployment target (backend projects.deployment_mode,
    // aws|localstack|offline). Absent on rows from pre-ST-3 localStorage caches.
    deployment_mode?: string;
    // P5.1: elected configuration-management tool. Backend `crud._with_cm_tool`
    // ALWAYS enriches project rows with this ('none' when unset), so any row
    // fetched through the API reliably carries it.
    cm_tool?: string;
    // T4 (migration 060): elected cloud provider. Backend
    // `projects.with_cm_sandbox` ALWAYS enriches rows with this ('aws' when
    // unset), so the column is the source of truth for generatorConfig.provider.
    cloud_provider?: 'aws' | 'gcp' | 'azure';
}

export interface GenerationMetadata {
    modelUsed: string;
    totalCost: number;
    promptTokens: number;
    completionTokens: number;
    totalTokens: number;
    cached: boolean;
    latencyMs?: number;
    failoverFrom?: string;
    failoverTo?: string;
}

interface GeneratorConfig {
    model: string;
    provider: CloudProvider;
}

export interface CostMetrics {
    currentMonthCost: number;
    projectedEndOfMonthCost: number;
    savingsVsLastMonth: number;
}

export interface UsageMetrics {
    totalGenerations: number;
    totalDeployments: number;
    successRate: number;
}

export interface TimeSeriesData {
    date: string;
    count: number;
}

export interface ModelPerformanceData {
    modelName: string;
    provider: string;
    successRate: number;
    usageCount: number;
}

export interface CloudProviderData {
    provider: string;
    percentage: number;
    cost: number;
}

interface AppState {
    // Auth State
    isAuthenticated: boolean;
    user: User | null;

    // Auth Config (discovered providers)
    authConfig: AuthConfig | null;
    isLoadingAuthConfig: boolean;

    // Navigation State
    currentView: View;

    // Project State
    currentProject: Project | null;
    
    // Generator State
    generatorConfig: GeneratorConfig;

    // Generation Metadata (from LiteLLM gateway responses)
    lastGenerationMetadata: GenerationMetadata | null;
    setGenerationMetadata: (metadata: Partial<GenerationMetadata>) => void;
    clearGenerationMetadata: () => void;
    setGenerationMetadataFromResponse: (response: LLMCompletionResponse) => void;

    // Analytics Metrics
    usageMetrics: UsageMetrics | null;
    costMetrics: CostMetrics | null;
    generationsOverTime: TimeSeriesData[];
    deploymentsOverTime: TimeSeriesData[];
    modelPerformance: ModelPerformanceData[];
    cloudProviderDistribution: CloudProviderData[];
    isLoadingMetrics: boolean;
    fetchMetrics: (projectId: string, timeRange?: string) => Promise<void>;

    // Model Configuration State
    modelConfigs: ModelConfig[];
    activeModelConfig: ModelConfig | null;
    isConfiguringModel: boolean;
    modelConfigError: string | null;
    testResults: { [configId: string]: TestResult };
    
    // Project State
    projects: Project[];
    isLoadingProjects: boolean;
    projectError: string | null;

    // Organization State (F8.6 — mirrors the projects triple exactly)
    orgs: Organization[];
    currentOrg: Organization | null;
    isLoadingOrgs: boolean;
    orgError: string | null;
    
    // Actions
    signIn: (user: User) => void;
    signOut: () => void;
    setAuthConfig: (config: AuthConfig) => void;
    navigate: (view: View) => void;
    setCurrentView: (view: View) => void;
    setProject: (project: Project) => void;
    setCurrentProjectId: (projectId: string) => Promise<void>;
    setGeneratorConfig: (config: Partial<GeneratorConfig>) => void;
    // T4: write-through cloud-provider election (PUT /api/projects carries
    // cloud_provider alongside cm_tool; throws on failure so callers revert).
    setProjectCloudProvider: (projectId: string, provider: CloudProvider | string) => Promise<void>;

    // Model Configuration Actions
    fetchModelConfigs: () => Promise<void>;
    createModelConfig: (config: Omit<ModelConfig, 'id' | 'userId' | 'createdAt' | 'updatedAt'> & { api_key: string }) => Promise<void>;
    updateModelConfig: (
      configId: string,
      config: Partial<Omit<ModelConfig, 'id' | 'userId' | 'projectId' | 'createdAt' | 'updatedAt'>> & { api_key?: string }
    ) => Promise<boolean>;
    deleteModelConfig: (configId: string) => Promise<void>;
    testModelConfig: (configId: string) => Promise<void>;
    setActiveModelConfig: (config: ModelConfig | null) => void;
    clearModelConfigError: () => void;

    // Project Actions
    listProjects: () => Promise<void>;
    createProject: (data: { name: string; description?: string }) => Promise<void>;
    updateProject: (projectId: string, data: { name: string; description?: string }) => Promise<void>;
    deleteProject: (projectId: string) => Promise<void>;
    setCurrentProject: (project: Project | null) => void;
    clearCurrentProject: () => void;

    // Organization Actions (F8.6)
    listOrgs: () => Promise<void>;
    setCurrentOrgId: (orgId: string) => Promise<void>;
    setCurrentOrg: (org: Organization | null) => void;
    clearCurrentOrg: () => void;
    
    // 🔧 FIX: Initialize authentication state
    initializeAuth: () => void;
    hasProjectEditAccess: (projectId: string) => boolean;
    isAdmin: () => boolean;

    // Simulation state
    deploymentMode: DeploymentMode;
    setDeploymentMode: (mode: DeploymentMode) => void;
}

/** Cached org roster from localStorage — malformed/absent cache reads as []. */
function readStoredOrgs(): Organization[] {
    try {
        const parsed = JSON.parse(localStorage.getItem('orgs') || '[]');
        return Array.isArray(parsed) ? (parsed as Organization[]) : [];
    } catch {
        return [];
    }
}

/** P1.1: resolve the active project from a freshly SORTED roster.
 *  The cached id wins while it still exists; otherwise the most-recently-
 *  updated project is auto-selected so a returning user never lands on a
 *  "No Project Selected" wall. Empty roster => null (onboarding path). */
function resolveActiveProject<T extends { id: string }>(sorted: T[], cachedId: string | null): T | null {
    if (sorted.length === 0) return null;
    const cached = cachedId ? sorted.find((p) => p.id === cachedId) : undefined;
    return cached ?? sorted[0];
}

/** ST-3: a loaded project's stored deployment target WINS over the browser-local
 *  cache. Malformed/absent values read as null => keep the current value (the
 *  localStorage cache remains the fallback when no project is loaded). The
 *  cache is refreshed too, so pre-project readers (e.g. the sandbox banner)
 *  converge on the project truth as soon as it loads. */
type DeploymentModeSetter = (partial: Partial<Pick<AppState, 'deploymentMode'>>) => void;

function hydrateDeploymentMode(set: DeploymentModeSetter, project: Project | null | undefined): void {
    const mode = project?.deployment_mode;
    if (mode !== 'aws' && mode !== 'localstack' && mode !== 'offline') return;
    localStorage.setItem('iacgenie_deployment_mode', mode);
    set({ deploymentMode: mode });
}

/** T4 (migration 060): SEED-ON-LOAD semantics — a loaded project's stored
 *  cloud_provider WINS over the runtime generator config (the column is the
 *  source of truth; reloads used to lose the topbar's CLOUD choice). Absent /
 *  malformed values keep the current runtime state untouched. */
type GeneratorProviderSetter = (
    partial: Partial<Pick<AppState, 'generatorConfig'>> |
        ((state: Pick<AppState, 'generatorConfig'>) => Partial<Pick<AppState, 'generatorConfig'>>)
) => void;

function seedGeneratorProvider(set: GeneratorProviderSetter, project: Project | null | undefined): void {
    const provider = project?.cloud_provider;
    if (provider !== 'aws' && provider !== 'gcp' && provider !== 'azure') return;
    set((state) => ({
        generatorConfig: { ...state.generatorConfig, provider: provider as CloudProvider },
    }));
}

export const useAppStore = create<AppState>((set, get) => ({
    // Initial State
    deploymentMode: (localStorage.getItem('iacgenie_deployment_mode') as DeploymentMode) || 'aws',
    isAuthenticated: false,
    user: null,
    authConfig: null,
    isLoadingAuthConfig: false,
    currentView: 'landing',
    currentProject: null,
    generatorConfig: {
        model: AVAILABLE_MODELS[0].id,
        provider: CloudProvider.AWS,
    },

    // Generation Metadata (from LiteLLM gateway responses)
    lastGenerationMetadata: null,

    // Analytics Metrics
    usageMetrics: null,
    costMetrics: null,
    generationsOverTime: [],
    deploymentsOverTime: [],
    modelPerformance: [],
    cloudProviderDistribution: [],
    isLoadingMetrics: false,

    // Model Configuration State
    modelConfigs: [],
    activeModelConfig: null,
    isConfiguringModel: false,
    modelConfigError: null,
    testResults: {},
    
    // Project State
    projects: [],
    isLoadingProjects: false,
    projectError: null,

    // Organization State
    orgs: [],
    currentOrg: null,
    isLoadingOrgs: false,
    orgError: null,

    // 🔧 FIX: Initialize authentication state from localStorage
    initializeAuth: () => {
        const storedUser = localStorage.getItem('iacgenie_user');
        const storedToken = localStorage.getItem('iacgenie_token');
        // Validate token: must be at least 100 chars and contain 3 segments
        const isValidToken = (token: string | null) => !!token && token.length > 100 && token.split('.').length === 3;
        if (storedUser && isValidToken(storedToken)) {
            try {
                const user = JSON.parse(storedUser);
                set({
                    isAuthenticated: true,
                    user,
                    currentView: 'dashboard',
                });
                // Auth state already validated above via localStorage reads
                
                // Load projects from localStorage on initialization
                const storedProjects = JSON.parse(localStorage.getItem('projects') || '[]');
                if (storedProjects.length > 0) {
                    set({ projects: storedProjects });
                    console.log('Loaded projects from localStorage during auth initialization');
                }
            } catch (error) {
                localStorage.removeItem('iacgenie_user');
                localStorage.removeItem('iacgenie_token');
                set({ isAuthenticated: false, user: null, currentView: 'landing' });
            }
        } else {
            localStorage.removeItem('iacgenie_user');
            localStorage.removeItem('iacgenie_token');
            set({ isAuthenticated: false, user: null, currentView: 'landing' });
        }
    },

    // Actions
    signIn: async (user) => {
        set({ isAuthenticated: true, user, currentView: 'dashboard' });
        
        // 🔧 FIX: Ensure token is stored in localStorage
        const token = localStorage.getItem('iacgenie_token');
        if (!token) {
            console.warn('No token found in localStorage after sign in');
        }
        
        // Load projects after sign in with error handling
        try {
            await get().listProjects();
        } catch (error) {
            console.warn('Failed to load projects after sign in:', error);
            // Set empty projects array to prevent infinite loading
            set({ 
                projects: [], 
                isLoadingProjects: false,
                projectError: 'Failed to load projects. Please try refreshing the page.'
            });
        }
        
        // Restore cached project on login
        const cachedProjectId = localStorage.getItem('currentProjectId');
        if (cachedProjectId) {
            try {
                // Fetch project details from API
                const project = await projectService.getProject(cachedProjectId);
                hydrateDeploymentMode(set, project);
                seedGeneratorProvider(set, project);
                set({ currentProject: project });
                // Sync with useProjectStore
                useProjectStore.getState().setCurrentProjectId(cachedProjectId);
            } catch (error) {
                console.warn('Failed to restore cached project:', error);
                // Clear invalid cached project
                localStorage.removeItem('currentProjectId');
            }
        }

        // F8.6 — organizations ride the same rails as projects: list them, then
        // honour the cached choice. Neither failure may block the dashboard.
        try {
            await get().listOrgs();
        } catch (error) {
            console.warn('Failed to load organizations after sign in:', error);
            set({
                orgs: [],
                isLoadingOrgs: false,
                orgError: 'Failed to load organizations. Please try refreshing the page.',
            });
        }

        const cachedOrgId = localStorage.getItem('currentOrgId');
        if (cachedOrgId) {
            try {
                await get().setCurrentOrgId(cachedOrgId);
            } catch (error) {
                console.warn('Failed to restore cached organization:', error);
                localStorage.removeItem('currentOrgId');
            }
        }
    },
    
    signOut: async () => {
        try {
            await localAuthService.logout();
        } catch (error) {
            console.error('Logout failed:', error);
        }
        set({ isAuthenticated: false, user: null, currentProject: null, orgs: [], currentOrg: null });
        // Clear cached project on logout
        localStorage.removeItem('currentProjectId');
        // F8.6 - the org context is per-session too; a shared machine must not
        // inherit the previous tenant's selection.
        localStorage.removeItem('currentOrgId');
        // Clear persisted Zustand auth state
        useAuthStore.getState().logout();
        
        // Hard navigation ON PURPOSE (P1.2): a full document load wipes all
        // in-memory stores so a shared machine never inherits the previous
        // tenant's session state. Do not route this through navigate().
        window.location.href = '/';
    },

    setAuthConfig: (config) => {
        // Store in localStorage for persistence across page loads
        try {
            localStorage.setItem('iacgenie_auth_config', JSON.stringify(config));
        } catch (e) {
            console.warn('[AuthConfig] Could not persist auth config to localStorage');
        }
        set({ authConfig: config });
    },

    setCurrentView: (view) => {
        set({ currentView: view });
    },
    
    navigate: (view: View) => {
        // Set the view first
        set({ currentView: view });
        
        // Update browser URL
        const pathMap: Record<View, string> = {
            'landing': '/',
            'signin': '/signin',
            'signup': '/signup',
            'forgot-password': '/forgot-password',
            'reset-password': '/reset-password',
            'dashboard': '/dashboard',
            'generator': '/generator',
            'deployments': '/deployments',
            'settings': '/settings',
            'developer': '/developer',
            'billing': '/billing',
            'audit-log': '/audit-log',
            'docs': '/docs',
            'about': '/about',
            'privacy': '/privacy',
            'terms': '/terms',
            'contact': '/contact',
            'aup': '/aup',
            'human-review': '/human-review',
            'drift': '/drift',
            'usage-analytics': '/usage-analytics',
            'team-members': '/team-members',
            'recipe-gallery': '/recipes',
            'license': '/license',
            'pipeline-dashboard': '/pipelines',
            'generator-agent': '/pipelines/:id/generate',
            'static-analysis': '/pipelines/:id/static-analysis',
            'plan-review': '/pipelines/:id/plan-review',
            'apply-review': '/pipelines/:id/apply-review',
            'escalation-handler': '/pipelines/:id/escalation',
            'session-manager': '/pipelines/:id/sessions',
            'pipeline-detail': '/pipelines/:id',
            'workspace-manager': '/workspace-manager',
            'agent-configuration': '/agent-configuration',
        };
        
        let path = pathMap[view];
        if (path) {
            if (path.includes('/:id')) {
                const activePipeline = usePipelineStore.getState().activePipeline;
                if (activePipeline?.id) {
                    path = path.replace('/:id', `/${activePipeline.id}`);
                } else {
                    path = '/pipelines';
                }
            }
            if (window.location.pathname !== path) {
                navigateInternal(path);   // was: window.location.href = path
            }
        }
    },
    
    setProject: (project) => set({ currentProject: project }),
    
    setCurrentProjectId: async (projectId: string) => {
        try {
            // Fetch project details from API
            const project = await projectService.getProject(projectId);
            
            if (project && project.id) {
                hydrateDeploymentMode(set, project);
                seedGeneratorProvider(set, project);
                set({ currentProject: project });
                
                // Persist to localStorage
                localStorage.setItem('currentProjectId', projectId);
            } else {
                console.warn('Project not found or invalid:', project, 'projectId:', projectId);
            }
            
            // Sync with useProjectStore
            useProjectStore.getState().setCurrentProjectId(projectId);
        } catch (error) {
            console.error('Failed to set current project:', error);
            throw error;
        }
    },
    
    setGeneratorConfig: (config) => set(state => ({
        generatorConfig: { ...state.generatorConfig, ...config }
    })),

    // T4: the project row is the source of truth for the cloud election. Write
    // through projectService.updateProject FIRST; local state updates only on
    // success (callers do their own optimistic flip + revert-on-failure). On
    // success also seed generatorConfig.provider so the NEXT generation run
    // uses the elected provider immediately.
    setProjectCloudProvider: async (projectId: string, provider: CloudProvider | string) => {
        await projectService.updateProject(projectId, { cloud_provider: provider } as never);
        const current = get().currentProject;
        if (current && current.id === projectId) {
            set({ currentProject: { ...current, cloud_provider: provider as Project['cloud_provider'] } });
        }
        // Explicit param annotation keeps the repo's degraded tsc pass (which
        // cannot resolve zustand/types) free of NEW implicit-any errors.
        set((state: Pick<AppState, 'generatorConfig'>) => ({
            generatorConfig: { ...state.generatorConfig, provider: provider as CloudProvider },
        }));
    },

    // Generation Metadata Actions
    setGenerationMetadata: (metadata) => set(state => {
        const existing = state.lastGenerationMetadata;
        return {
            lastGenerationMetadata: existing
                ? { ...existing, ...metadata }
                : {
                      modelUsed: metadata.modelUsed ?? '',
                      totalCost: metadata.totalCost ?? 0,
                      promptTokens: metadata.promptTokens ?? 0,
                      completionTokens: metadata.completionTokens ?? 0,
                      totalTokens: metadata.totalTokens ?? 0,
                      cached: metadata.cached ?? false,
                      failoverFrom: metadata.failoverFrom,
                      failoverTo: metadata.failoverTo,
                  },
        };
    }),
    clearGenerationMetadata: () => set({ lastGenerationMetadata: null }),
    setGenerationMetadataFromResponse: (response) => set({
        lastGenerationMetadata: {
            modelUsed: response.model_used,
            totalCost: response.total_cost,
            promptTokens: response.usage.prompt_tokens,
            completionTokens: response.usage.completion_tokens,
            totalTokens: response.usage.total_tokens,
            cached: response.cached,
            latencyMs: response.latency_ms_ms ?? 0,
            failoverFrom: response.failover_from,
            failoverTo: response.failover_to,
        }
    }),

    // Analytics Actions
    // Delegates to services/analyticsService so the rolling-window maths, the
    // endpoint and the failure contract live in ONE tested place (U1.12).
    fetchMetrics: async (projectId: string, timeRange: string = 'last-30-days') => {
        set({ isLoadingMetrics: true });
        try {
            const preset = timeRange === 'last-7-days' ? '7d' : timeRange === 'last-90-days' ? '90d' : '30d';
            const payload = await fetchUsageAnalytics({ projectId, range: preset });
            set({
                usageMetrics: payload.usageMetrics,
                costMetrics: payload.costMetrics,
                generationsOverTime: payload.generationsOverTime,
                deploymentsOverTime: payload.deploymentsOverTime,
                modelPerformance: payload.modelPerformance,
                cloudProviderDistribution: payload.cloudProviderDistribution
            });
        } catch (error) {
            console.error("Failed to fetch metrics", error);
        } finally {
            set({ isLoadingMetrics: false });
        }
    },

    // Model Configuration Actions
    fetchModelConfigs: async () => {
        try {
            set({ isConfiguringModel: true, modelConfigError: null });
            
            // 🔧 FIX: Use stored token instead of Firebase SDK
            const token = localAuthService.getAuthToken();
            if (!token) {
                throw new Error('User not authenticated - No token found');
            }
            
            const projectId = get().currentProject?.id;
            if (!projectId) {
                set({ modelConfigError: 'No project selected. Please select or create a project first.', isConfiguringModel: false });
                return;
            }
            const response = await fetch(`/api/model-configs/${projectId}`, {
                headers: {
                    'Authorization': `Bearer ${token}`,
                    'Content-Type': 'application/json',
                },
            });
            
            if (!response.ok) {
                throw new Error(`Failed to fetch model configs: ${response.statusText}`);
            }
            
            const data = await response.json();
            const configs = (data.configs || []).map((c: any) => ({
                ...c,
                model_name: c.model_name || c.model
            }));
            set({ modelConfigs: configs, isConfiguringModel: false });
        } catch (error) {
            set({ 
                modelConfigError: error instanceof Error ? error.message : 'Failed to fetch model configs',
                isConfiguringModel: false 
            });
        }
    },
    
    createModelConfig: async (config) => {
        try {
            set({ isConfiguringModel: true, modelConfigError: null });
            
            // 🔧 FIX: Use stored token instead of Firebase SDK
            const token = localAuthService.getAuthToken();
            if (!token) {
                throw new Error('User not authenticated - No token found');
            }
            
            const projectId = get().currentProject?.id;
            if (!projectId) {
                throw new Error('No project selected');
            }
            const response = await fetch(`/api/model-configs/${projectId}`, {
                method: 'POST',
                headers: {
                    'Authorization': `Bearer ${token}`,
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify(config),
            });
            
            if (!response.ok) {
                const errorData = await response.json();
                throw new Error(errorData.message || `Failed to create model config: ${response.statusText}`);
            }
            
            // Refresh the list
            await get().fetchModelConfigs();
        } catch (error) {
            set({ 
                modelConfigError: error instanceof Error ? error.message : 'Failed to create model config',
                isConfiguringModel: false 
            });
        }
    },
    
    // NOTE: parameters are annotated explicitly because this file's
    // pre-existing unresolved imports ('./types', zustand) defeat contextual
    // typing and would otherwise add NEW implicit-any tsc signatures.
    updateModelConfig: async (
        configId: string,
        config: Partial<Omit<ModelConfig, 'id' | 'userId' | 'projectId' | 'createdAt' | 'updatedAt'>> & { api_key?: string }
    ) => {
        try {
            set({ isConfiguringModel: true, modelConfigError: null });

            const token = localAuthService.getAuthToken();
            if (!token) {
                throw new Error('User not authenticated - No token found');
            }

            const projectId = get().currentProject?.id;
            if (!projectId) {
                throw new Error('Select a project before updating a model configuration');
            }

            const response = await fetch(`/api/model-configs/${projectId}/${configId}`, {
                method: 'PUT',
                headers: {
                    'Authorization': `Bearer ${token}`,
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify(config),
            });

            if (!response.ok) {
                // FastAPI errors carry `detail`; tolerate `message` too.
                const errorData = await response.json().catch(() => ({}));
                throw new Error(errorData.detail || errorData.message || `Failed to update model config: ${response.statusText}`);
            }

            await get().fetchModelConfigs();
            return true;
        } catch (error) {
            set({
                modelConfigError: error instanceof Error ? error.message : 'Failed to update model config',
                isConfiguringModel: false,
            });
            return false;
        }
    },
    
    deleteModelConfig: async (configId) => {
        try {
            set({ isConfiguringModel: true, modelConfigError: null });
            
            // 🔧 FIX: Use stored token instead of Firebase SDK
            const token = localAuthService.getAuthToken();
            if (!token) {
                throw new Error('User not authenticated - No token found');
            }
            
            const projectId = get().currentProject?.id;
            if (!projectId) {
                throw new Error('No project selected');
            }
            const response = await fetch(`/api/model-configs/${projectId}/${configId}`, {
                method: 'DELETE',
                headers: {
                    'Authorization': `Bearer ${token}`,
                    'Content-Type': 'application/json',
                },
            });
            
            if (!response.ok) {
                const errorData = await response.json();
                throw new Error(errorData.message || `Failed to delete model config: ${response.statusText}`);
            }
            
            // Remove from local state
            set(state => ({
                modelConfigs: state.modelConfigs.filter(config => config.id !== configId),
                isConfiguringModel: false
            }));
        } catch (error) {
            set({ 
                modelConfigError: error instanceof Error ? error.message : 'Failed to delete model config',
                isConfiguringModel: false 
            });
        }
    },
    
    testModelConfig: async (configId) => {
        try {
            // 🔧 FIX: Use stored token instead of Firebase SDK
            const token = localAuthService.getAuthToken();
            if (!token) {
                throw new Error('User not authenticated - No token found');
            }
            
            const projectId = get().currentProject?.id;
            if (!projectId) {
                throw new Error('No project selected');
            }
            const response = await fetch(`/api/model-configs/${projectId}/${configId}/test`, {
                method: 'POST',
                headers: {
                    'Authorization': `Bearer ${token}`,
                    'Content-Type': 'application/json',
                },
            });
            
            if (!response.ok) {
                const errorData = await response.json();
                throw new Error(errorData.message || `Failed to test model config: ${response.statusText}`);
            }
            
            const data = await response.json();
            set(state => ({
                testResults: {
                    ...state.testResults,
                    [configId]: data.result
                }
            }));
        } catch (error) {
            set(state => ({
                testResults: {
                    ...state.testResults,
                    [configId]: {
                        success: false,
                        message: error instanceof Error ? error.message : 'Test failed',
                        provider: 'unknown',
                        model_name: 'unknown',
                        request: {},
                        response: error instanceof Error ? error.message : 'Test failed',
                        status_code: null
                    }
                }
            }));
        }
    },
    
    setActiveModelConfig: (config) => set({ activeModelConfig: config }),
    
    clearModelConfigError: () => set({ modelConfigError: null }),

    // Project Actions
    listProjects: async () => {
        set({ isLoadingProjects: true, projectError: null });
        try {
            const projects = await projectService.listProjects();
            const projectsList = Array.isArray(projects) ? projects : [];

            let finalProjects = projectsList;
            if (projectsList.length === 0) {
                const storedProjects = JSON.parse(localStorage.getItem('projects') || '[]');
                if (storedProjects.length > 0) {
                    console.log('Loading projects from localStorage fallback');
                    finalProjects = storedProjects;
                }
            } else {
                localStorage.setItem('projects', JSON.stringify(projectsList));
            }

            // P0.5 ordering contract (unchanged), then P1.1 resolution.
            const sorted = sortByUpdatedDesc(finalProjects);
            set({ projects: sorted, isLoadingProjects: false });

            // P1.1: never leave a user WITH projects unselected. Idempotent:
            // a valid cached id makes this a no-op (dropdown remounts, signIn
            // boot re-runs, races between them — all land on the same choice).
            const cachedId = localStorage.getItem('currentProjectId');
            const active = resolveActiveProject(sorted, cachedId);
            if (active && (active.id !== cachedId || !get().currentProject)) {
                // Persist exactly like manual selection (useAppStore.setCurrentProjectId
                // :467-487) minus the redundant getProject round-trip — we already hold the row.
                localStorage.setItem('currentProjectId', active.id);
                hydrateDeploymentMode(set, active);
                seedGeneratorProvider(set, active);
                set({ currentProject: active });
                useProjectStore.getState().setCurrentProjectId(active.id); // writes cache again + fetches meta
            }
        } catch (error) {
            // Offline floor: same resolver, now picking from the SORTED cache.
            const storedProjects = JSON.parse(localStorage.getItem('projects') || '[]');
            const sorted = sortByUpdatedDesc(storedProjects as Project[]);
            const cachedId = localStorage.getItem('currentProjectId');
            const active = resolveActiveProject(sorted, cachedId);
            if (active) {
                localStorage.setItem('currentProjectId', active.id);
                hydrateDeploymentMode(set, active);
                seedGeneratorProvider(set, active);
                useProjectStore.getState().setCurrentProjectId(active.id);
            }
            set({
                projects: sorted,
                currentProject: active,
                isLoadingProjects: false,
                projectError: error instanceof Error ? error.message : 'Failed to load projects',
            });
        }
    },
    createProject: async (data) => {
        // Prevent duplicate requests
        const state = get();
        if (state.isLoadingProjects) {
            console.log('Projects operation already in progress, skipping duplicate request');
            return;
        }
        
        set({ isLoadingProjects: true, projectError: null });
        
        // Add timeout to prevent infinite loading
        const timeoutPromise = new Promise((_, reject) => {
            setTimeout(() => reject(new Error('Request timeout')), 10000);
        });
        
        try {
            const projectPromise = projectService.createProject(data);
            const project = await Promise.race([projectPromise, timeoutPromise]) as any;
            
            if (project && project.id) {
                // Store currentProjectId
                localStorage.setItem('currentProjectId', project.id);
                
                // Get current projects from localStorage
                const storedProjects = JSON.parse(localStorage.getItem('projects') || '[]');
                const newProjects = [...storedProjects, project];
                
                // Persist to localStorage FIRST
                localStorage.setItem('projects', JSON.stringify(newProjects));
                
                hydrateDeploymentMode(set, project);
                seedGeneratorProvider(set, project);
                // Update Zustand state SECOND (so it reads from localStorage)
                set({ 
                    projects: newProjects, 
                    isLoadingProjects: false, 
                    currentProject: project 
                });
            }
        } catch (error) {
            console.error('Failed to create project:', error);
            set({ 
                projectError: error instanceof Error ? error.message : 'Failed to create project', 
                isLoadingProjects: false 
            });
            throw error;
        }
    },
    updateProject: async (projectId, data) => {
        // Prevent duplicate requests
        const state = get();
        if (state.isLoadingProjects) {
            console.log('Projects operation already in progress, skipping duplicate request');
            return;
        }
        
        set({ isLoadingProjects: true, projectError: null });
        
        // Add timeout to prevent infinite loading
        const timeoutPromise = new Promise((_, reject) => {
            setTimeout(() => reject(new Error('Request timeout')), 10000);
        });
        
        try {
            const updatedPromise = projectService.updateProject(projectId, data);
            const updated = await Promise.race([updatedPromise, timeoutPromise]) as any;
            
            set(state => ({
                projects: state.projects.map(p => p.id === projectId ? updated : p),
                isLoadingProjects: false,
                currentProject: state.currentProject && state.currentProject.id === projectId ? updated : state.currentProject
            }));
            if (get().currentProject?.id === projectId) {
                hydrateDeploymentMode(set, updated as Project);
                seedGeneratorProvider(set, updated as Project);
            }
        } catch (error) {
            console.error('Failed to update project:', error);
            set({ 
                projectError: error instanceof Error ? error.message : 'Failed to update project', 
                isLoadingProjects: false 
            });
            throw error;
        }
    },
    deleteProject: async (projectId) => {
        // Prevent duplicate requests
        const state = get();
        if (state.isLoadingProjects) {
            console.log('Projects operation already in progress, skipping duplicate request');
            return;
        }
        
        set({ isLoadingProjects: true, projectError: null });
        
        // Add timeout to prevent infinite loading
        const timeoutPromise = new Promise((_, reject) => {
            setTimeout(() => reject(new Error('Request timeout')), 10000);
        });
        
        try {
            const deletePromise = projectService.deleteProject(projectId);
            await Promise.race([deletePromise, timeoutPromise]);
            
            set(state => {
                const projects = state.projects.filter(p => p.id !== projectId);
                const currentProject = state.currentProject && state.currentProject.id === projectId ? (projects[0] || null) : state.currentProject;
                return { projects, isLoadingProjects: false, currentProject };
            });
            if (get().currentProject) hydrateDeploymentMode(set, get().currentProject);
            if (get().currentProject) seedGeneratorProvider(set, get().currentProject);
        } catch (error) {
            console.error('Failed to delete project:', error);
            set({ 
                projectError: error instanceof Error ? error.message : 'Failed to delete project', 
                isLoadingProjects: false 
            });
            throw error;
        }
    },
    setCurrentProject: (project) => set({ currentProject: project }),
    clearCurrentProject: () => set({ currentProject: null }),

    // Organization Actions (F8.6) — deliberate twin of the project actions above:
    // same "fresh API wins, localStorage is the offline floor" rule, same
    // swallow-and-record-error posture so a flaky /api/orgs never blanks the app.
    listOrgs: async () => {
        set({ isLoadingOrgs: true, orgError: null });
        try {
            const page = await orgService.listOrganizations();
            const fetched = Array.isArray(page?.items) ? page.items : [];

            // Remember the newest proof we have; fall back to it when the API
            // answers with nothing (first boot, empty roster, transient 5xx).
            if (fetched.length > 0) {
                localStorage.setItem('orgs', JSON.stringify(fetched));
            }
            const storedCurrentId = localStorage.getItem('currentOrgId');
            const remembered = fetched.find((org: Organization) => org.id === storedCurrentId);
            const currentOrg = remembered ?? get().currentOrg ?? (fetched[0] ?? null);

            set({ orgs: fetched, currentOrg, isLoadingOrgs: false });
        } catch (error) {
            const storedOrgs = readStoredOrgs();
            const storedCurrentId = localStorage.getItem('currentOrgId');
            const fallback =
                storedOrgs.find((org: Organization) => org.id === storedCurrentId) ?? (storedOrgs[0] ?? null);

            set({
                orgs: storedOrgs,
                currentOrg: fallback,
                isLoadingOrgs: false,
                orgError: error instanceof Error ? error.message : 'Failed to load organizations',
            });
        }
    },
    setCurrentOrgId: async (orgId: string) => {
        const known = get().orgs.find((org: Organization) => org.id === orgId);
        if (known) {
            set({ currentOrg: known });
            localStorage.setItem('currentOrgId', orgId);
            return;
        }
        // Unknown id: prove it against the API instead of believing localStorage.
        await get().listOrgs();
        const refreshed = get().orgs.find((org: Organization) => org.id === orgId);
        if (refreshed) {
            set({ currentOrg: refreshed });
            localStorage.setItem('currentOrgId', orgId);
            return;
        }
        console.warn('[orgs] Organization not found or not accessible:', orgId);
    },
    setCurrentOrg: (org: Organization | null) => set({ currentOrg: org }),
    clearCurrentOrg: () => set({ currentOrg: null }),
    hasProjectEditAccess: (projectId: string) => {
        const user = get().user;
        if (!user) return false;
        // Global admin check (works for users with roles.global or direct role field)
        const globalRole = user.roles?.global || (user as any).role;
        if (globalRole === 'admin') return true;
        // Project-level owner/admin check
        const projectRole = user.roles?.projects?.[projectId];
        return projectRole === 'owner' || projectRole === 'admin';
    },
    isAdmin: () => {
        const user = get().user;
        if (!user) return false;
        const globalRole = user.roles?.global || (user as any).role;
        return globalRole === 'admin';
    },
    setDeploymentMode: (mode: DeploymentMode) => {
        const previous = get().deploymentMode;
        // Optimistic: browser cache updates immediately (today's semantics, and
        // the offline fallback when no project is loaded).
        localStorage.setItem('iacgenie_deployment_mode', mode);
        set({ deploymentMode: mode });

        const project = get().currentProject;
        if (!project?.id) return; // No project selected: browser-local only.

        // ST-3: persist to the project row. Fire-and-forget; on failure revert
        // the optimistic value so the UI never claims a save that did not happen.
        projectService
            .updateProject(project.id, { deployment_mode: mode })
            .then((updated) => {
                const row = updated as unknown as Project;
                // Explicit annotations: some tsc passes in this repo cannot
                // resolve zustand's contextual types, leaving these params
                // implicit-any (ST-3 keeps the error set flat).
                set((state: AppState) => ({
                    currentProject:
                        state.currentProject?.id === project.id
                            ? { ...state.currentProject, ...row }
                            : state.currentProject,
                    projects: state.projects.map((p: Project) =>
                        p.id === project.id ? { ...p, ...row } : p
                    ),
                }));
            })
            .catch((error) => {
                console.error('Failed to persist deployment mode to project:', error);
                toast.error('Could not save the deployment target to the project — reverted.');
                set({ deploymentMode: previous });
                localStorage.setItem('iacgenie_deployment_mode', previous);
            });
    },
}));