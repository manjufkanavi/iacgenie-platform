// SPDX-License-Identifier: MPL-2.0
import React, { useState, useEffect, useMemo } from 'react';
import Card from '../ui/Card';
import Button from '../ui/Button';
import Badge from '../ui/Badge';
import Select from '../ui/Select';
import Modal from '../ui/Modal';
import ConfirmDialog from '../ui/ConfirmDialog';
import { Skeleton } from '../ui/Skeleton';
import PageHeader from '../layout/PageHeader';
import Input from '../ui/Input';
import DeploymentPreviewModal from '../common/DeploymentPreviewModal';
import PermissionDenied from '../components/ui/PermissionDenied';
import { useAbilities } from '../hooks/useAbilities';
import LogViewer from '../LogViewer';
import { ICONS } from '../constants.ts';
import { deploymentService, DeploymentRecord } from '../services/deploymentService';
import { providerColor } from '../utils/providerColors'; // P2-2 — shared provider color language
import { generationService } from '../services/generationService';
import { Generation } from '../types';
import { DeploymentStatus, CloudProvider, OutputType } from '../types';
import { getStatusVariant } from './DashboardPage'; // Re-using this handy function
import { useAppStore } from '../store/useAppStore';
import { useProjectStore } from '../store/useProjectStore';
import { toast } from 'react-hot-toast';
import { AlertTriangle, Check, Copy, X } from 'lucide-react';
import { DeploymentLog } from '../types';

const ProviderLogo: React.FC<{ provider: CloudProvider }> = ({ provider }) => {
    const logos: Record<CloudProvider, React.ReactNode> = {
        [CloudProvider.AWS]: <ICONS.AWS_LOGO size={24} />,
        [CloudProvider.GCP]: <ICONS.GCP_LOGO size={24} />,
        [CloudProvider.AZURE]: <ICONS.AZURE_LOGO size={24} />,
    };
    return <div className="w-6 h-6">{logos[provider]}</div>;
}

// UX-R9 — chip labels mirror the <option> copy above the table verbatim, so a chip
// never claims a status spelling the select does not offer.
const STATUS_FILTER_LABELS: Record<string, string> = {
    success: 'Success',
    running: 'Running',
    failed: 'Failed',
    pending: 'Pending',
};

const PROVIDER_FILTER_LABELS: Record<string, string> = {
    aws: 'AWS',
    gcp: 'GCP',
    azure: 'Azure',
};

/** How long the copy button wears its check mark. */
const COPY_FEEDBACK_MS = 1500;

// UX-R9 — deployment ids are UUID-ish; 36 characters of hash in a table cell is noise.
// Threshold 16 keeps short/human ids (and every existing fixture) rendering whole.
const truncateId = (id: string): string => (id.length > 16 ? `${id.slice(0, 8)}…${id.slice(-4)}` : id);

const DeploymentsPage: React.FC = () => {
  const { currentProjectId } = useProjectStore();
  // F8.4 - starting a deployment is a member errand; TEARING one down is not.
  // The abilities endpoint decides (it knows overrides), the UI merely obeys.
  const abilities = useAbilities({ projectId: currentProjectId });
  const canCreateDeployment = abilities.can('deployment:create');
  const canTeardown = abilities.can('deployment:teardown');
  const [deployments, setDeployments] = useState<DeploymentRecord[]>([]);
  const [generations, setGenerations] = useState<Generation[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // Filters
  const [statusFilter, setStatusFilter] = useState<string>('all');
  const [providerFilter, setProviderFilter] = useState<string>('all');

  // Log Viewer State
  const [isLogViewerOpen, setIsLogViewerOpen] = useState(false);
  const [selectedDeployment, setSelectedDeployment] = useState<DeploymentRecord | null>(null);
  const [deploymentLogs, setDeploymentLogs] = useState<DeploymentLog | null>(null);
  const [isLogsLoading, setIsLogsLoading] = useState(false);

  // Create Deployment Modal State
  const [isCreateModalOpen, setIsCreateModalOpen] = useState(false);
  const [newDeployment, setNewDeployment] = useState({
    generationId: '',
    provider: 'aws',
    region: 'us-west-2',
    credentialsId: ''
  });

  // Deployment Preview Modal State
  const [isPreviewModalOpen, setIsPreviewModalOpen] = useState(false);

  // UX-R2 — teardown confirms in-page; the native confirm dialog is gone from this page.
  const [pendingTeardownId, setPendingTeardownId] = useState<string | null>(null);

  // UX-R9 — which row's id is currently wearing its "copied" confirmation.
  const [copiedId, setCopiedId] = useState<string | null>(null);

  useEffect(() => {
    const fetchData = async () => {
      if (!currentProjectId) return;
      
      setIsLoading(true);
      setError(null);
      
      try {
        // Load deployments and generations in parallel
        const [deploymentsData, generationsData] = await Promise.all([
          deploymentService.listDeployments(currentProjectId),
          generationService.listGenerations(currentProjectId)
        ]);
        
        setDeployments(deploymentsData);
        setGenerations(generationsData.generations.map(g => ({
          ...g,
          provider: g.provider as CloudProvider,
        })) as Generation[]);
      } catch (err) {
        const errorMessage = err instanceof Error ? err.message : 'Failed to fetch deployments';
        setError(errorMessage);
        toast.error(errorMessage);
        console.error('Failed to fetch deployments:', err);
      } finally {
        setIsLoading(false);
      }
    };
    fetchData();
  }, [currentProjectId]);

  const handleDeleteDeployment = async () => {
    if (!currentProjectId || !pendingTeardownId) return;

    const deploymentId = pendingTeardownId;
    setPendingTeardownId(null);
    try {
      await deploymentService.deleteDeployment(currentProjectId, deploymentId);
      setDeployments(prev => prev.filter(d => d.id !== deploymentId));
      toast.success('Deployment deleted successfully');
    } catch (err) {
      const errorMessage = err instanceof Error ? err.message : 'Failed to delete deployment';
      toast.error(errorMessage);
    }
  };

  const handleViewLogs = async (deployment: DeploymentRecord) => {
    setSelectedDeployment(deployment);
    setIsLogViewerOpen(true);
    setIsLogsLoading(true);
    try {
      // For now, use the deployment logs from the record
      const logs: DeploymentLog = {
        plan: deployment.logs.find(log => log.stage === 'plan')?.message || 'No plan logs available',
        apply: deployment.logs.find(log => log.stage === 'apply')?.message || 'No apply logs available',
        output: deployment.outputs ? JSON.stringify(deployment.outputs, null, 2) : 'No outputs available'
      };
      setDeploymentLogs(logs);
    } catch (error) {
      console.error('Failed to fetch deployment logs:', error);
      toast.error('Failed to load deployment logs');
    } finally {
      setIsLogsLoading(false);
    }
  };
  
  const handleCloseLogs = () => {
    setIsLogViewerOpen(false);
    setSelectedDeployment(null);
    setDeploymentLogs(null);
  }

  // UX-R9 — the clipboard is absent off-HTTPS and in locked-down browsers; fail
  // loudly rather than pretending the id landed. House shape: LicensePage.copyInstanceId.
  const handleCopyId = async (id: string) => {
    try {
      await navigator.clipboard.writeText(id);
      setCopiedId(id);
      window.setTimeout(() => setCopiedId((current) => (current === id ? null : current)), COPY_FEEDBACK_MS);
    } catch {
      toast.error('Clipboard unavailable — copy the ID manually');
    }
  };

  // UX-R9 — a row click is a convenience duplicate of the row's own "View Logs"
  // action. A click that STARTED on a control inside the row belongs to that control
  // alone, which is why the permission-gated buttons below stay byte-for-byte untouched.
  const handleRowOpen = (event: React.MouseEvent<HTMLTableRowElement>, dep: DeploymentRecord) => {
    if ((event.target as HTMLElement).closest('button, a, input, select, textarea')) return;
    void handleViewLogs(dep);
  };

  const filteredDeployments = useMemo(() => {
    return deployments
      .filter(d => statusFilter === 'all' || d.status.toLowerCase() === statusFilter)
      .filter(d => providerFilter === 'all' || d.provider === providerFilter);
  }, [deployments, statusFilter, providerFilter]);

  // UX-R9 — chips mirror the selects. 'all' means "no filter", so it never chips.
  const activeFilters = useMemo(() => {
    const chips: Array<{ key: string; label: string; clear: () => void }> = [];
    if (statusFilter !== 'all') {
      chips.push({
        key: 'status',
        label: `Status: ${STATUS_FILTER_LABELS[statusFilter] ?? statusFilter}`,
        clear: () => setStatusFilter('all'),
      });
    }
    if (providerFilter !== 'all') {
      chips.push({
        key: 'provider',
        label: `Provider: ${PROVIDER_FILTER_LABELS[providerFilter] ?? providerFilter}`,
        clear: () => setProviderFilter('all'),
      });
    }
    return chips;
  }, [statusFilter, providerFilter]);

  const clearFilters = () => {
    setStatusFilter('all');
    setProviderFilter('all');
  };

  // Get available generations for deployment creation
  const availableGenerations = generations.filter(g => g.status === 'COMPLETED');

  const renderEmptyState = () => (
    // U1.13 — same empty state, two densities: stacked thumb-sized actions and
    // roomier copy on phones, the compact desktop row unchanged.
    <div className="text-center p-8 sm:p-16">
        <ICONS.EMPTY_BOX size={48} />
        <h2 className="mt-6 text-lg font-semibold text-slate-900 dark:text-slate-50 sm:text-xl">No Deployments Found</h2>
        <p className="mt-2 text-[15px] text-slate-500 dark:text-slate-400 sm:text-base">
          Get started by generating and deploying your first piece of infrastructure.
        </p>
        <div className="mt-6 flex flex-col items-stretch gap-3 sm:flex-row sm:items-center sm:justify-center sm:gap-4 sm:space-x-4">
            <Button variant="primary" onClick={() => useAppStore.getState().navigate('generator')} className="min-h-[44px] w-full sm:w-auto">
              Generate Infrastructure
            </Button>
            {canCreateDeployment ? (
              <Button
                variant="secondary"
                onClick={() => setIsCreateModalOpen(true)}
                disabled={availableGenerations.length === 0}
                className="min-h-[44px] w-full sm:w-auto"
              >
                Deploy Existing Generation
              </Button>
            ) : (
              <PermissionDenied compact action="deployment:create" requiredRole="member" />
            )}
        </div>
    </div>
  );

  // Handle missing project gracefully
  // U1.10 — EVERY branch of this page renders the SAME single <h1>: the
  // page-title lives in the house PageHeader, never in a branch-local snippet.
  const pageHeader = (
    <PageHeader
      title="Deployments"
      subtitle="Monitor, manage, and debug your infrastructure deployments."
      actions={
        currentProjectId ? (
          canCreateDeployment ? (
            <Button onClick={() => setIsCreateModalOpen(true)} disabled={availableGenerations.length === 0}>
              Create Deployment
            </Button>
          ) : (
            <PermissionDenied compact action="deployment:create" requiredRole="member" />
          )
        ) : undefined
      }
    />
  );

  if (!currentProjectId) {
    return (
      <div className="space-y-6">
        {pageHeader}
        <div className="text-center py-8">
        <p className="text-slate-500 dark:text-slate-400 mb-4">No project selected</p>
        <p className="text-sm text-slate-500 dark:text-slate-400">Please create or select a project to view deployments.</p>
        <Button
          variant="primary"
          onClick={() => useAppStore.getState().navigate('settings')}
        >
          Go to Project Settings
        </Button>
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="space-y-8">
        {pageHeader}
        <Card className="p-6 border-red-200 bg-red-50">
          <div className="flex items-center space-x-3">
            <div className="flex-shrink-0">
              <div className="w-10 h-10 bg-red-500 rounded-lg flex items-center justify-center text-white">
                <AlertTriangle className="w-5 h-5" aria-hidden="true" />
              </div>
            </div>
            <div className="flex-1">
              <h4 className="font-semibold text-red-800">Error Loading Deployments</h4>
              <p className="text-sm text-red-700">{error}</p>
            </div>
            <Button 
              variant="secondary" 
              size="sm"
              onClick={() => window.location.reload()}
            >
              Retry
            </Button>
          </div>
        </Card>
      </div>
    );
  }

  return (
    <div className="space-y-8">
        <LogViewer
            isOpen={isLogViewerOpen}
            onClose={handleCloseLogs}
            deployment={selectedDeployment ? {
              id: selectedDeployment.id,
              projectName: selectedDeployment.id, // Using ID as name for now
              provider: selectedDeployment.provider as CloudProvider,
              type: OutputType.OPENTOFU, // Default to OpenTofu
              status: selectedDeployment.status as DeploymentStatus,
              timestamp: new Date(selectedDeployment.createdAt).toLocaleDateString(),
              createdAt: selectedDeployment.createdAt
            } : null}
            logs={deploymentLogs}
            isLoading={isLogsLoading}
        />

        {/* Create Deployment Modal */}
        <Modal isOpen={isCreateModalOpen} onClose={() => setIsCreateModalOpen(false)} title="Review Deployment">
          <div className="space-y-4">
            {/* Provider Selection */}
            <div>
              <Select
                label="Cloud Provider"
                value={newDeployment.provider}
                onChange={e => setNewDeployment(prev => ({ ...prev, provider: e.target.value }))}
                required
              >
                <option value="aws">AWS</option>
                <option value="gcp">Google Cloud Platform</option>
                <option value="azure">Microsoft Azure</option>
              </Select>
            </div>

            <div>
              <Input
                id="region"
                label="Region"
                value={newDeployment.region}
                onChange={e => setNewDeployment(prev => ({ ...prev, region: e.target.value }))}
                placeholder="e.g., us-west-2"
                required
              />
            </div>

            <div>
              <Select
                label="Generation" 
                value={newDeployment.generationId} 
                onChange={e => setNewDeployment(prev => ({ ...prev, generationId: e.target.value }))}
                required
              >
                <option value="">Select a generation...</option>
                {availableGenerations.map(gen => (
                  <option key={gen.id} value={gen.id}>
                    {gen.prompt.substring(0, 50)}... ({gen.provider})
                  </option>
                ))}
              </Select>
            </div>

            <div className="pt-4 border-t">
              <p className="text-sm text-slate-500 dark:text-slate-400 mb-3">Preview of resources to be created:</p>
              <div className="bg-blue-50 p-4 rounded-lg text-sm">
                <p className="text-blue-800 font-medium">Cloud: {newDeployment.provider.toUpperCase()}</p>
                <p className="text-blue-700">Region: {newDeployment.region}</p>
                <p className="text-blue-600 mt-1">This deployment will create infrastructure based on the selected generation.</p>
              </div>
            </div>

            <div className="pt-4 border-t">
              <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-50 mb-2">Important:</h4>
              <ul className="text-xs text-slate-600 dark:text-slate-300 space-y-1">
                <li>• This will create actual cloud resources</li>
                <li>• You will be charged for the created infrastructure</li>
                <li>• Review your cloud provider pricing before confirming</li>
              </ul>
            </div>

            <div className="flex justify-end space-x-3 pt-4">
              <Button variant="secondary" onClick={() => {
                setIsCreateModalOpen(false);
                setNewDeployment({ generationId: '', provider: 'aws', region: 'us-west-2', credentialsId: '' });
              }} disabled={false}>
                Cancel
              </Button>
              <Button type="button" onClick={(e) => {
                e.preventDefault();
                if (newDeployment.generationId && newDeployment.provider && newDeployment.region) {
                  setIsCreateModalOpen(false);
                  setIsPreviewModalOpen(true);
                } else {
                  toast.error('Please fill in all fields');
                }
              }} disabled={false}>
                Preview
              </Button>
            </div>
          </div>
        </Modal>

        {/* Deployment Preview Modal */}
        <DeploymentPreviewModal 
          isOpen={isPreviewModalOpen}
          onClose={() => setIsPreviewModalOpen(false)}
          generationId={newDeployment.generationId}
          provider={newDeployment.provider}
          region={newDeployment.region}
        />

        {/* UX-R2 — destructive teardown confirms in-page (house ConfirmDialog). */}
        <ConfirmDialog
          isOpen={pendingTeardownId !== null}
          onClose={() => setPendingTeardownId(null)}
          onConfirm={handleDeleteDeployment}
          title="Delete Deployment"
          description="Are you sure you want to delete this deployment? This action cannot be undone."
          confirmLabel="Delete"
        />

        {/* Page Header — house component, the page's only <h1> */}
        {pageHeader}

        {/* Filters and Table Card */}
        <Card padding="none">
            {/* Filter Controls */}
            <div className="border-b border-slate-200 dark:border-slate-600">
                <div className="p-4 grid grid-cols-1 md:grid-cols-3 gap-4">
                    <Select id="deployment-status-filter" label="Filter by Status" value={statusFilter} onChange={e => setStatusFilter(e.target.value)}>
                        <option value="all">All Statuses</option>
                        <option value="success">Success</option>
                        <option value="running">Running</option>
                        <option value="failed">Failed</option>
                        <option value="pending">Pending</option>
                    </Select>
                     <Select id="deployment-provider-filter" label="Filter by Provider" value={providerFilter} onChange={e => setProviderFilter(e.target.value)}>
                        <option value="all">All Providers</option>
                        <option value="aws">AWS</option>
                        <option value="gcp">GCP</option>
                        <option value="azure">Azure</option>
                    </Select>
                    {/* Date filter could be added here */}
                </div>

                {/* UX-R9 — applied filters echo as removable chips; nothing chips while
                    both selects sit on 'all', so the row cannot nag an unfiltered view. */}
                {activeFilters.length > 0 && (
                    <div
                        role="group"
                        aria-label="Active filters"
                        data-testid="deployments-filter-chips"
                        className="flex flex-wrap items-center gap-2 px-4 pb-4"
                    >
                        {activeFilters.map(filter => (
                            <span
                                key={filter.key}
                                data-testid={`deployments-filter-chip-${filter.key}`}
                                className="inline-flex items-center gap-1 rounded-full border border-slate-300 bg-white px-3 py-1 text-xs font-semibold text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-300"
                            >
                                {filter.label}
                                <button
                                    type="button"
                                    data-testid={`deployments-filter-remove-${filter.key}`}
                                    aria-label={`Remove ${filter.label} filter`}
                                    onClick={filter.clear}
                                    className="-mr-1 rounded-full p-0.5 text-slate-400 transition-colors hover:bg-slate-100 hover:text-slate-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary dark:hover:bg-slate-700 dark:hover:text-slate-200 max-md:min-h-[44px] max-md:min-w-[44px]"
                                >
                                    <X className="h-3 w-3" aria-hidden="true" />
                                </button>
                            </span>
                        ))}
                        <Button
                            variant="ghost"
                            size="sm"
                            data-testid="deployments-clear-filters"
                            onClick={clearFilters}
                        >
                            <X className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                            Clear all
                        </Button>
                    </div>
                )}
            </div>

            {/* Deployments Table */}
            {isLoading ? (
                // UX-R9 — shape-matched rows instead of a bare sentence. The sentence
                // survives for assistive tech as sr-only copy (house shape: the
                // analytics/review-queue/drift-inbox loading frames).
                <div
                    className="p-6"
                    data-testid="deployments-loading-state"
                    role="status"
                    aria-live="polite"
                >
                    <span className="sr-only">Loading deployments…</span>
                    <div className="space-y-4" aria-hidden="true">
                        {[0, 1, 2].map(row => (
                            <div key={row} className="grid grid-cols-2 gap-4 md:grid-cols-6">
                                <Skeleton className="h-4 w-32" />
                                <Skeleton className="h-4 w-20" />
                                <Skeleton className="h-4 w-24" />
                                <Skeleton className="h-5 w-16 rounded-full" />
                                <Skeleton className="h-4 w-24" />
                                <Skeleton className="h-4 w-28" />
                            </div>
                        ))}
                    </div>
                </div>
            ) : filteredDeployments.length === 0 ? (
                renderEmptyState()
            ) : (
                <div className="overflow-x-auto">
                    <table className="min-w-full divide-y divide-slate-200 dark:divide-slate-600">
                        <thead className="bg-slate-50 dark:bg-slate-700/50">
                            <tr>
                                <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wider">Deployment ID</th>
                                <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wider">Provider</th>
                                <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wider">Region</th>
                                <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wider">Status</th>
                                <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wider">Created</th>
                                <th scope="col" className="relative px-6 py-3"><span className="sr-only">Actions</span></th>
                            </tr>
                        </thead>
                        <tbody className="bg-white dark:bg-slate-800 divide-y divide-slate-200 dark:divide-slate-600">
                            {filteredDeployments.map(dep => (
                                <tr
                                    key={dep.id}
                                    data-testid={`deployment-row-${dep.id}`}
                                    onClick={event => handleRowOpen(event, dep)}
                                    className="cursor-pointer transition-colors hover:bg-slate-50 dark:hover:bg-slate-700/50"
                                >
                                    <td className="px-6 py-4 whitespace-nowrap">
                                        <div className="flex items-center gap-1.5">
                                            <span
                                                className="font-mono text-sm font-medium text-slate-900 dark:text-slate-50"
                                                title={dep.id}
                                                data-testid={`deployment-id-${dep.id}`}
                                            >
                                                {truncateId(dep.id)}
                                            </span>
                                            <button
                                                type="button"
                                                data-testid={`deployment-copy-${dep.id}`}
                                                aria-label={copiedId === dep.id ? 'Deployment ID copied' : `Copy deployment ID ${dep.id}`}
                                                title={copiedId === dep.id ? 'Copied' : 'Copy deployment ID'}
                                                onClick={() => void handleCopyId(dep.id)}
                                                className="rounded p-1 text-slate-400 transition-colors hover:bg-slate-100 hover:text-slate-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-primary dark:hover:bg-slate-700 dark:hover:text-slate-200 max-md:min-h-[44px] max-md:min-w-[44px]"
                                            >
                                                {copiedId === dep.id ? (
                                                    <Check className="h-3.5 w-3.5 text-emerald-500 dark:text-emerald-400" aria-hidden="true" />
                                                ) : (
                                                    <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                                                )}
                                            </button>
                                        </div>
                                        <div
                                            className="max-w-[16rem] truncate text-sm text-slate-500 dark:text-slate-400"
                                            title={dep.generationId}
                                        >
                                            Generation: {dep.generationId}
                                        </div>
                                    </td>
                                    <td className="px-6 py-4 whitespace-nowrap">
                                        <div className="flex items-center">
                                            {/* P2-2 — leading provider dot: one color per cloud, everywhere. */}
                                            <span
                                                aria-hidden="true"
                                                data-testid={`deployment-provider-dot-${dep.id}`}
                                                className={`mr-2 h-2.5 w-2.5 shrink-0 rounded-full ${providerColor(dep.provider)}`}
                                            />
                                            <ProviderLogo provider={dep.provider as CloudProvider} />
                                            <span className="ml-2 text-sm font-medium text-slate-900 dark:text-slate-50">{dep.provider.toUpperCase()}</span>
                                        </div>
                                    </td>
                                    <td className="px-6 py-4 whitespace-nowrap text-sm text-slate-900 dark:text-slate-50">{dep.region}</td>
                                    <td className="px-6 py-4 whitespace-nowrap">
                                        <Badge variant={getStatusVariant(dep.status as DeploymentStatus)}>{dep.status}</Badge>
                                    </td>
                                    <td className="px-6 py-4 whitespace-nowrap text-sm text-slate-500 dark:text-slate-400">
                                        {new Date(dep.createdAt).toLocaleDateString()}
                                    </td>
                                    <td className="px-6 py-4 whitespace-nowrap text-right text-sm font-medium space-x-2">
                                        <Button variant="secondary" size="sm" onClick={() => handleViewLogs(dep)}>
                                            View Logs
                                        </Button>
                                        {canTeardown ? (
                                            <Button variant="danger" size="sm" onClick={() => setPendingTeardownId(dep.id)}>
                                                Delete
                                            </Button>
                                        ) : (
                                            <PermissionDenied
                                                compact
                                                action="deployment:teardown"
                                                requiredRole="admin"
                                                title="Only an admin can tear a deployment down"
                                            />
                                        )}
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            )}
        </Card>
    </div>
  );
};

export default DeploymentsPage;