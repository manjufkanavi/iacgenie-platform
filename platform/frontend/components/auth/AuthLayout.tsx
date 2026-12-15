// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R4 — split shell for the public auth pages (SignIn / SignUp).
 *
 * Left: ambient brand panel (presentational copy, hidden below lg). Right:
 * the page's own column, safely centered — `m-auto` degrades to top-aligned
 * document scroll when the form is taller than the viewport (an `items-center`
 * fixed-height pane would clip the top).
 *
 * Motion lives in the pages' <Reveal> wrappers; this shell is static CSS, so
 * prefers-reduced-motion needs no special handling here.
 */
import React from 'react';
import { Cloud, ScrollText, ShieldCheck } from 'lucide-react';
import BrandMark from '../../ui/BrandMark';

interface AuthLayoutProps {
    children: React.ReactNode;
}

// Copy reused verbatim from pages/LandingPage.tsx (hero) and
// landing/FeaturesSection.tsx (features) — no new product claims.
const VALUE_BULLETS = [
    {
        icon: Cloud,
        title: 'Multi-Cloud Support',
        description: 'Generate infrastructure for AWS, Google Cloud Platform, and Azure from a single interface.',
    },
    {
        icon: ShieldCheck,
        title: 'Security & Compliance',
        description: 'Enterprise-grade security with RBAC, SOC2 compliance, and comprehensive audit logging.',
    },
    {
        icon: ScrollText,
        title: 'Audit & Compliance',
        description: 'Track every change with comprehensive audit logs and compliance reporting.',
    },
];

const AuthLayout: React.FC<AuthLayoutProps> = ({ children }) => (
    <div className="min-h-screen flex bg-slate-50 dark:bg-slate-900" data-testid="auth-layout">
        {/* Ambient brand panel — hidden below lg, purely presentational. */}
        <aside className="relative hidden lg:flex lg:w-2/5 flex-col justify-between overflow-hidden bg-slate-900 dark:bg-slate-950 px-10 xl:px-14 py-12">
            {/* Mesh: brand-orange token + indigo-500 (#6366f1) radial glows,
                low opacity, dark-mode tuned. Decorative only. */}
            <div
                aria-hidden="true"
                data-testid="auth-brand-mesh"
                className="pointer-events-none absolute inset-0 opacity-[0.18] dark:opacity-[0.30] [background-image:radial-gradient(circle_at_18%_20%,var(--color-brand-primary),transparent_55%),radial-gradient(circle_at_82%_78%,#6366f1,transparent_60%)]"
            />
            <div className="relative">
                <BrandMark size="lg" withWordmark wordmarkClassName="text-lg font-bold text-white" />
            </div>
            <div className="relative">
                {/* <p>, not a heading: pages own their single <h1> (house rule). */}
                <p className="text-3xl xl:text-4xl font-extrabold tracking-tight leading-tight text-white">
                    Build Cloud Infrastructure<br />at the Speed of Thought
                </p>
                <p className="mt-4 max-w-md text-base font-medium text-slate-300">
                    Iacgenie uses AI to translate your natural language requests into production-grade
                    OpenTofu, Docker &amp; Kubernetes code in seconds. Multi-cloud support for AWS,
                    Google Cloud &amp; Azure.
                </p>
                <ul className="mt-10 space-y-5">
                    {VALUE_BULLETS.map(({ icon: Icon, title, description }) => (
                        <li key={title} className="flex items-start gap-3">
                            <Icon className="mt-0.5 h-5 w-5 shrink-0 text-brand-primary" aria-hidden="true" />
                            <span>
                                <span className="block text-sm font-bold text-white">{title}</span>
                                <span className="block text-sm text-slate-500 dark:text-slate-400">{description}</span>
                            </span>
                        </li>
                    ))}
                </ul>
            </div>
            <p className="relative text-xs font-semibold text-slate-400 dark:text-slate-400">
                Role-based access control · SOC2 compliant · Complete audit trails
            </p>
        </aside>

        {/* Right pane — the page's column, safely centered. */}
        <main className="flex flex-1">
            <div className="m-auto flex w-full justify-center px-4 py-8 sm:px-6 lg:px-8">
                {children}
            </div>
        </main>
    </div>
);

export default AuthLayout;
