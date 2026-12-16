// SPDX-License-Identifier: MPL-2.0
import React, { useEffect, useState } from 'react';
import { BrowserRouter, Route, Routes } from 'react-router-dom';
import { MotionConfig } from 'framer-motion';
import GeneratorUI from './GeneratorUI';
import LayoutShell from './layout/LayoutShell';
import Header from './layout/Header';
import Footer from './layout/Footer';
import Toast from './ui/Toast';
import AboutUsPage from './pages/AboutUsPage';
import DashboardPage from './pages/DashboardPage';
import DeploymentsPage from './pages/DeploymentsPage';
import DocsPage from './pages/DocsPage';
import PrivacyPolicyPage from './pages/PrivacyPolicyPage';
import SettingsPage from './pages/SettingsPage';
import { View } from './types';

// New page imports
import AcceptableUsePolicyPage from './pages/AcceptableUsePolicyPage';
import VerifyOtpPage from './pages/VerifyOtpPage';
import ContactUsPage from './pages/ContactUsPage';
import ForgotPasswordPage from './pages/ForgotPasswordPage';
import DriftInboxPage from './pages/DriftInboxPage';
import ProposalsInboxPage from './pages/ProposalsInboxPage';
import LandingPage from './pages/LandingPage';
import SignInPage from './pages/SignInPage';
import SignUpPage from './pages/SignUpPage';
// Lazy-loaded: monaco-editor (4.7MB) is heavy; keep it out of
// the entry chunk so the landing page / dashboard paint immediately.
const MonacoWorkspacePanel = React.lazy(() => import('./ui/MonacoWorkspacePanel'));
import TermsOfServicePage from './pages/TermsOfServicePage';
import UsageAnalyticsPage from './pages/UsageAnalyticsPage';
import VerifyEmailPage from './pages/VerifyEmailPage';
import ResetPasswordPage from './pages/ResetPasswordPage';
import PipelineDashboardPage from './pages/PipelineDashboardPage';
import PipelineDetailView from './pages/PipelineDetailView';
import RetiredRouteRedirects from './routes/RetiredRouteRedirects';
import ArchitectPage from './pages/ArchitectPage';
import RecipeGalleryPage from './pages/RecipeGalleryPage';
import ImportWizardPage from './pages/ImportWizardPage';
import AppErrorBoundary from './common/AppErrorBoundary';
// MonacoWorkspacePanel is lazy-loaded above to keep monaco out of the entry chunk.
import { localAuthService } from './services/localAuthService';
import { useAppStore } from './store/useAppStore';
import { ProtectedRoute, PublicOnlyRoute } from './auth/ProtectedRoute';

import { useLocation, useNavigate } from 'react-router-dom';
import { setInternalNavigator } from './lib/routerBridge';

// Component to sync React Router location changes with Zustand store
const LocationSyncer: React.FC = () => {
  const location = useLocation();
  const currentView = useAppStore(state => state.currentView);
  const setCurrentView = useAppStore(state => state.setCurrentView);

  useEffect(() => {
    const pathToView: Record<string, View> = {
      '/': 'landing',
      '/signin': 'signin',
      '/signup': 'signup',
      '/forgot-password': 'forgot-password',
      '/reset-password': 'reset-password',
      '/dashboard': 'dashboard',
      '/generator': 'generator',
      '/deployments': 'deployments',
      '/settings': 'settings',
      '/docs': 'docs',
      '/about': 'about',
      '/privacy': 'privacy',
      '/terms': 'terms',
      '/contact': 'contact',
      '/aup': 'aup',
      '/drift-inbox': 'drift-inbox',
      '/proposals-inbox': 'proposals-inbox',
      '/usage-analytics': 'usage-analytics',
      '/recipes': 'recipe-gallery',
      '/workspace-manager': 'workspace-manager',
      // Pipeline agentic loop routes
      '/pipelines': 'pipeline-dashboard',
      '/pipelines/:id/generate': 'generator-agent',
      '/pipelines/:id/static-analysis': 'static-analysis',
      '/pipelines/:id/plan-review': 'plan-review',
      '/pipelines/:id/apply-review': 'apply-review',
      '/pipelines/:id/escalation': 'escalation-handler',
      '/pipelines/:id/sessions': 'session-manager',
    };
    
    // For parameterized routes like /pipelines/:id, we need basic matching
    let view = pathToView[location.pathname];
    if (!view) {
      // U1.6 — /settings/<tab> deep links resolve to the settings view.
      if (location.pathname.startsWith('/settings/')) {
        view = 'settings';
      } else if (location.pathname.startsWith('/pipelines/')) {
        if (location.pathname.endsWith('/generate')) {
          view = 'generator-agent';
        } else if (location.pathname.endsWith('/static-analysis')) {
          view = 'static-analysis';
        } else if (location.pathname.endsWith('/plan-review')) {
          view = 'plan-review';
        } else if (location.pathname.endsWith('/apply-review')) {
          view = 'apply-review';
        } else if (location.pathname.endsWith('/escalation')) {
          view = 'escalation-handler';
        } else if (location.pathname.endsWith('/sessions')) {
          view = 'session-manager';
        } else {
          view = 'pipeline-detail';
        }
      }
    }
    
    if (view && view !== currentView) {
      setCurrentView(view);
    }
  }, [location.pathname, currentView, setCurrentView]);

  return null;
};

// P1.2 — hand the router's navigate() to the store-level bridge so
// navigate(view) from non-React code becomes a client-side push.
const RouterBridgeRegistrar: React.FC = () => {
  const navigate = useNavigate();
  useEffect(() => {
    setInternalNavigator((path) => navigate(path));
    return () => setInternalNavigator(null);
  }, [navigate]);
  return null;
};

// P1.2 — full reloads used to reset scroll; SPA pushes don't. Public pages
// scroll the window (LayoutShell resets its own <main>).
const ScrollReset: React.FC = () => {
  const { pathname } = useLocation();
  useEffect(() => { window.scrollTo(0, 0); }, [pathname]);
  return null;
};

const PublicLayout: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const isAuthenticated = useAppStore(state => state.isAuthenticated);
  const [toast, setToast] = useState<{ message: string; type?: 'success' | 'info' | 'warning' } | null>(null);
  const [showToast, setShowToast] = useState(false);

  const handleNavigate = (view: View) => {
    useAppStore.getState().navigate(view);
  };

  const showToastNotification = (message: string, type: 'success' | 'info' | 'warning' = 'info') => {
    setToast({ message, type });
    setShowToast(true);
  };

  const closeToast = () => {
    setShowToast(false);
  };

  return (
    <div className="min-h-screen flex flex-col bg-white dark:bg-slate-950 text-gray-900 dark:text-slate-100 transition-colors duration-200">
      <Header onNavigate={handleNavigate} isAuthenticated={isAuthenticated} />
      <main className="flex-grow pt-20">
        {children}
      </main>
      <Footer onNavigate={handleNavigate} showToast={showToastNotification} />
      {showToast && toast && (
        <Toast
          message={toast.message}
          type={toast.type || 'info'}
          onClose={closeToast}
        />
      )}
    </div>
  );
};

// P4.1 — Docs/API Reference belong to whichever home the visitor is in:
// the authenticated app shell, or the marketing site for anonymous readers.
const DocsSurfaceLayout: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const isAuthenticated = useAppStore(state => state.isAuthenticated);
  if (isAuthenticated) {
    return <LayoutShell>{children}</LayoutShell>;
  }
  return <PublicLayout>{children}</PublicLayout>;
};

const App: React.FC = () => {
  const { isAuthenticated, currentView, signIn, initializeAuth } = useAppStore();
  const [isInitialized, setIsInitialized] = useState(false);
  
  // Sync browser URL changes with Zustand store (now handled by LocationSyncer component)

  useEffect(() => {
    // 🔧 FIX: Initialize authentication state from localStorage on app startup
    const initializeApp = async () => {
      try {
        // First, try to restore auth state from localStorage
        initializeAuth();
        // Then check for existing authentication via localAuthService
        const user = localAuthService.getCurrentUser();
        if (user) {
          signIn(user);
        }
      } catch (error) {
        console.error('Failed to initialize authentication:', error);
        // Clear any invalid auth data
        await localAuthService.logout();
      } finally {
        setIsInitialized(true);
      }
    };
    initializeApp();
  }, [signIn, initializeAuth]);

  useEffect(() => {
    // On view change, update the document title for better browser history
    const viewTitles: Record<View, string> = {
      'landing': 'Welcome',
      'signin': 'Sign In',
      'signup': 'Sign Up',
      'forgot-password': 'Forgot Password',
      'dashboard': 'Dashboard',
      'generator': 'Generate',
      'deployments': 'Deployments',
      'settings': 'Settings',
      'developer': 'Developer Settings',
      'billing': 'Billing',
      'audit-log': 'Audit Log',
      'docs': 'Documentation',
      'about': 'About Us',
      'privacy': 'Privacy Policy',
      'terms': 'Terms of Service',
      'contact': 'Contact Us',
      'aup': 'Acceptable Use Policy',
      'human-review': 'Human Review Queue',
      'drift-inbox': 'Drift',
      'proposals-inbox': 'Proposals',
      'usage-analytics': 'Usage Analytics',
      'team-members': 'Team Members',
      'license': 'Licensing',
      // Pipeline agentic loop views
      'pipeline-dashboard': 'Runs',
      'generator-agent': 'Generator Agent',
      'static-analysis': 'Static Analysis',
      'plan-review': 'Plan Review',
      'apply-review': 'Apply Review',
      'escalation-handler': 'Escalation Handler',
      'session-manager': 'Session Manager',
      'reset-password': 'Reset Password',
      'pipeline-detail': 'Run Detail',
      'workspace-manager': 'Project Editor',
      'agent-configuration': 'Agent Configuration',
      'recipe-gallery': 'Recipe Gallery',
    };
    document.title = `${viewTitles[currentView] || 'App'} - Iacgenie AI`;
  }, [currentView]);

  const handleSignIn = async (user: any) => {
    try {
      signIn(user);
    } catch (err: any) {
      console.error('Login error:', err);
    }
  };

  const handleNavigate = (view: View) => {
    useAppStore.getState().navigate(view);
  };

  const renderDashboardLayout = () => (
    <LayoutShell>
      {renderContent()}
    </LayoutShell>
  );

  const renderContent = () => {
    switch (currentView) {
      // Public pages
      case 'landing': return <LandingPage onNavigate={handleNavigate} />;
      case 'signin': return <SignInPage onSignIn={handleSignIn} onNavigate={handleNavigate} />;
      case 'signup': return <SignUpPage onNavigate={handleNavigate} />;
      case 'forgot-password': return <ForgotPasswordPage onNavigate={handleNavigate} />;
      case 'reset-password': return <ResetPasswordPage onNavigate={handleNavigate} />;
      case 'about': return <AboutUsPage />;
      case 'privacy': return <PrivacyPolicyPage />;
      case 'terms': return <TermsOfServicePage />;
      case 'contact': return <ContactUsPage />;
      case 'aup': return <AcceptableUsePolicyPage />;
      case 'docs': return <DocsPage />;
      // Authenticated pages - Pages that don't require onNavigate prop
      case 'dashboard': return <DashboardPage />;
      case 'generator': return <GeneratorUI />;
      case 'deployments': return <DeploymentsPage />;
      case 'settings': return <SettingsPage />;
      // F2.8: the drift inbox - what the fleet ACTUALLY looks like versus the code.
      case 'drift-inbox': return <DriftInboxPage />;
      // T4 (kanban t_85105564): the remediation proposals inbox - review/approve/
      // reject/rollback the drafts the drift lane commissions.
      case 'proposals-inbox': return <ProposalsInboxPage />;
      case 'usage-analytics': return <UsageAnalyticsPage />;
      // P5.6: the recipe gallery - browse/submit/moderate/rate + instantiate.
      case 'recipe-gallery': return <RecipeGalleryPage />;
      // Pipeline agentic loop pages (placeholder - to be implemented)
      case 'pipeline-dashboard': return <PipelineDashboardPage />;
      case 'generator-agent': return <PipelineDetailView />;
      case 'static-analysis': return <PipelineDetailView />;
      case 'plan-review': return <PipelineDetailView />;
      case 'apply-review': return <PipelineDetailView />;
      case 'escalation-handler': return <PipelineDetailView />;
      case 'session-manager': return <PipelineDetailView />;
      case 'workspace-manager': return <MonacoWorkspacePanel files={[]} selectedFile={null} onFileSelect={() => {}} />;
      default:
        // Fallback logic
        return isAuthenticated ? <DashboardPage /> : <LandingPage onNavigate={handleNavigate} />;
    }
  };

  // Show loading state only while initializing authentication, not while loading projects
  if (!isInitialized) {
    return (
      <div className="flex items-center justify-center min-h-screen bg-gray-50">
        <div className="text-center">
          <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-brand-primary mx-auto mb-4"></div>
          <p className="text-gray-600">Initializing Iacgenie AI...</p>
        </div>
      </div>
    );
  }

  return (
    <AppErrorBoundary>
      {/* Shared motion policy: framer-motion JS animations honour the OS
          reduced-motion setting (CSS-only coverage lives in tokens.css). */}
      <MotionConfig reducedMotion="user">
      <BrowserRouter>
        <React.Suspense fallback={null}>
        <RouterBridgeRegistrar />
        <LocationSyncer />
        <ScrollReset />
        <Routes>
            {/* Email verification route */}
          <Route path="/verify-email/:token" element={<VerifyEmailPage />} />
          {/* OTP verification route */}
          <Route path="/verify-otp/:token" element={<VerifyOtpPage />} />

        {/* Public-only routes — redirect to dashboard if already authenticated */}
        <Route path="/signin" element={<PublicOnlyRoute><SignInPage onSignIn={handleSignIn} onNavigate={handleNavigate} /></PublicOnlyRoute>} />
        <Route path="/signup" element={<PublicOnlyRoute><SignUpPage onNavigate={handleNavigate} /></PublicOnlyRoute>} />
        <Route path="/forgot-password" element={<PublicOnlyRoute><ForgotPasswordPage onNavigate={handleNavigate} /></PublicOnlyRoute>} />
        <Route path="/reset-password" element={<PublicOnlyRoute><ResetPasswordPage onNavigate={handleNavigate} /></PublicOnlyRoute>} />
        <Route path="/about" element={<PublicLayout><AboutUsPage /></PublicLayout>} />
        <Route path="/privacy" element={<PublicLayout><PrivacyPolicyPage /></PublicLayout>} />
        <Route path="/terms" element={<PublicLayout><TermsOfServicePage /></PublicLayout>} />
        <Route path="/contact" element={<PublicLayout><ContactUsPage /></PublicLayout>} />
        <Route path="/aup" element={<PublicLayout><AcceptableUsePolicyPage /></PublicLayout>} />
        <Route path="/docs" element={<DocsSurfaceLayout><DocsPage /></DocsSurfaceLayout>} />

        {/* Protected routes — require authentication */}
        <Route path="/dashboard" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/generator" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/deployments" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/settings" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        {/* U1.6 — settings tabs are addressable: /settings/models-style deep links. */}
        <Route path="/settings/:tab" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        {/* F2.8 — Drift Inbox: filtered drift events, diff viewer, triage and the
            Propose-AI-Fix bridge into the guarded remediation loop. Accepts
            ?event=<id> so a notification bell deep-link lands on the finding. */}
        <Route path="/drift-inbox" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        {/* T4 (kanban t_85105564) - Proposals Inbox: the guarded remediation loop's
            review surface. Accepts ?proposal=<id> so a deep link lands on the item. */}
        <Route path="/proposals-inbox" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/usage-analytics" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        {/* P5.6 - Recipe Gallery: the browsable face of the F3.2 catalog. */}
        <Route path="/recipes" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/workspace-manager" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        {/* F3.5 — Architect stage: priced design proposals, compared and selected
            before anything reaches the Generator. Protected exactly like its
            siblings; rendered directly (rather than through renderContent) because
            it is a destination of its own, not a pipeline sub-view. */}
        <Route path="/architect" element={<ProtectedRoute><LayoutShell><ArchitectPage /></LayoutShell></ProtectedRoute>} />
        {/* F6.6 — Brownfield import wizard: Connect -> Discover -> Generate -> Review -> Adopt.
            Like /architect it is a destination of its own, rendered directly under LayoutShell. */}
        <Route path="/import" element={<ProtectedRoute><LayoutShell><ImportWizardPage /></LayoutShell></ProtectedRoute>} />
        {/* Pipeline agentic loop routes */}
        <Route path="/pipelines" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/pipelines/:id/generate" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/pipelines/:id/static-analysis" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/pipelines/:id/plan-review" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/pipelines/:id/apply-review" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/pipelines/:id/escalation" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
        <Route path="/pipelines/:id/sessions" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />

        {/* 301 redirects for deleted routes — the table lives in
            routes/RetiredRouteRedirects.tsx. GT-3: /tofu-workbench now redirects to
            /generator, because the Generator's Monaco workspace is the single OpenTofu
            surface (GENERATOR_TOFU_FLOW_SPEC.md section 5). Called as a function (not
            <RetiredRouteRedirects />) because <Routes> only accepts <Route>/Fragment
            children — the call expands to a Fragment of <Route>s. */}
        {RetiredRouteRedirects()}

        {/* Home route - renders outside LayoutShell */}
        <Route path="/" element={<LandingPage onNavigate={handleNavigate} />} />

        {/* Fallback to dashboard layout for all other routes when authenticated */}
        <Route path="*" element={<ProtectedRoute>{renderDashboardLayout()}</ProtectedRoute>} />
      </Routes>
        </React.Suspense>
    </BrowserRouter>
      </MotionConfig>
  </AppErrorBoundary>
);
}

export default App;