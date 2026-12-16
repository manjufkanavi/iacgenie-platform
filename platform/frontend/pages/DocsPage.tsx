// SPDX-License-Identifier: MPL-2.0
/**
 * Customer-facing documentation.
 *
 * Rewrite per EVOLUTION-PLAN T3: every claim below traces to a verified
 * capability in the product surface (Generator entry modes, Deployments
 * filters, Drift Inbox vocabulary, roles.ts, PricingSection copy, ...).
 * Internal API contracts, compliance certifications and fabricated CLI
 * content were removed deliberately — do not reintroduce them.
 *
 * Test gates (tests/glossary.test.ts): this file must keep the literal
 * `{ id: 'glossary', title: 'Glossary' }` entry and render
 * `Object.entries(GLOSSARY)` with data-testid="docs-glossary".
 */
import React, { useState, useEffect, useRef } from 'react';
import CodeBlock from '../ui/CodeBlock';
import Card from '../ui/Card';
import { GLOSSARY } from '../constants/glossary';
import { ROLES } from '../constants/roles';

const DOC_SECTIONS = [
    { id: 'getting-started', title: 'Getting Started' },
    { id: 'generating-infrastructure', title: 'Generating Infrastructure' },
    { id: 'runs-and-reviews', title: 'Runs & Human Review' },
    { id: 'deploying', title: 'Deploying' },
    { id: 'git-integration', title: 'Git Integration' },
    { id: 'collaboration', title: 'Team Collaboration' },
    { id: 'drift-detection', title: 'Drift Detection' },
    { id: 'recipes-and-architect', title: 'Recipes & Architect' },
    { id: 'billing-and-usage', title: 'Billing & Usage' },
    { id: 'security', title: 'Security' },
    { id: 'faq', title: 'FAQ' },
    { id: 'glossary', title: 'Glossary' },
];

/** Plan tiers mirrored verbatim from the public pricing page — never let these drift. */
const PLANS = [
    {
        name: 'Starter',
        price: 'Free',
        period: '',
        description:
            'Perfect for individual developers getting started with infrastructure automation. Try Iacgenie free and see how fast you can build cloud infrastructure.',
        features: [
            'Up to 10 generations per month',
            'Single cloud provider support',
            'Basic OpenTofu generation',
            'Community support',
        ],
    },
    {
        name: 'Professional',
        price: '$49',
        period: 'per user/month',
        description:
            'For teams building production infrastructure at scale. Get unlimited generations, multi-cloud support, and team collaboration features.',
        features: [
            'Unlimited generations',
            'Multi-cloud support (AWS/GCP/Azure)',
            'GitHub integration',
            'Team collaboration features',
            'Priority support',
        ],
    },
    {
        name: 'Enterprise',
        price: 'Custom',
        period: '',
        description:
            'For organizations requiring advanced security, compliance, and dedicated support. Custom pricing with on-premise deployment options available.',
        features: [
            'Everything in Professional',
            'On-premise deployment option',
            'SSO/SAML integration',
            'Dedicated support manager',
            'Custom SLA options',
        ],
    },
];

const ENTRY_MODES = [
    {
        name: 'Prompt',
        description: 'Describe the infrastructure you want in plain language and let IaCGenie plan, generate and validate it.',
    },
    {
        name: 'Recipes',
        description: 'Start from a ready-made recipe in the Recipe Gallery and instantiate it into a guided design session.',
    },
    {
        name: 'Architect',
        description: 'Compare concrete architecture designs, each with a price estimate, before committing to one.',
    },
    {
        name: 'Import',
        description: 'Bring existing infrastructure under IaCGenie with the guided import wizard.',
    },
];

const DEPLOYMENT_STATUSES = ['Success', 'Running', 'Failed', 'Pending'];

const DRIFT_SEVERITIES = ['critical', 'high', 'medium', 'low'];

const DRIFT_STATUSES = ['open', 'acknowledged', 'snoozed', 'resolved'];

const FAQ_ITEMS = [
    {
        question: 'Which cloud providers are supported?',
        answer: 'AWS, GCP and Azure.',
    },
    {
        question: 'What output types can IaCGenie generate?',
        answer: 'OpenTofu, Docker and Kubernetes.',
    },
    {
        question: 'Which Git hosts can I connect?',
        answer: 'GitHub and GitLab. Connect them from Settings → Git Repositories.',
    },
    {
        question: 'Can I generate with a local model?',
        answer:
            'Yes. Open Settings → AI Models and pick a local Ollama model instead of a cloud provider. Generation is blocked until a model is configured.',
    },
    {
        question: 'Who can manage billing and delete a project?',
        answer: 'Only users with the Owner role.',
    },
    {
        question: 'How do failed deployments get retried?',
        answer: 'Open the Deployments page and use Retry on the failed deployment.',
    },
];

const SAMPLE_PROMPT =
    'Create a public S3 bucket for website hosting in us-east-1 with versioning enabled and a default index.html document.';

const DocsPage: React.FC = () => {
    const [activeSection, setActiveSection] = useState<string>(DOC_SECTIONS[0].id);
    const sectionRefs = useRef<Record<string, HTMLElement | null>>({});

    useEffect(() => {
        const observer = new IntersectionObserver(
            (entries) => {
                entries.forEach((entry) => {
                    if (entry.isIntersecting) {
                        setActiveSection(entry.target.id);
                    }
                });
            },
            { rootMargin: `-100px 0px -80% 0px`, threshold: 0 }
        );

        DOC_SECTIONS.forEach((section) => {
            const el = sectionRefs.current[section.id];
            if (el) observer.observe(el);
        });

        return () => observer.disconnect();
    }, []);

    const assignRef = (id: string) => (el: HTMLElement | null) => {
        sectionRefs.current[id] = el;
    };

    const h2Class = 'text-2xl font-bold text-slate-900 dark:text-slate-50 pb-2 mb-4 border-b border-slate-200 dark:border-slate-600';
    const h3Class = 'text-lg font-semibold text-slate-900 dark:text-slate-50 mt-6 mb-2';
    const bodyClass = 'text-slate-700 dark:text-slate-200 leading-relaxed';
    const secondaryClass = 'text-slate-600 dark:text-slate-300';

    const DocsContent = () => (
        <article className="space-y-12">
            {/* Hero */}
            <div className="mb-2">
                <p className="text-sm font-semibold text-brand-primary">Iacgenie Documentation</p>
                <h1 className="mt-1 text-4xl sm:text-5xl font-extrabold tracking-tight text-slate-900 dark:text-slate-50">
                    Documentation
                </h1>
                <p className={`mt-4 text-lg ${bodyClass}`}>
                    IaCGenie turns plain-language descriptions into validated Infrastructure-as-Code — OpenTofu,
                    Docker and Kubernetes across AWS, GCP and Azure. These docs cover generating infrastructure,
                    reviewing and deploying it, and running it with your team.
                </p>
            </div>

            {/* 1 — Getting Started */}
            <section id="getting-started" ref={assignRef('getting-started')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Getting Started</h2>
                <p className={bodyClass}>
                    This guide walks you from sign-up to your first generated infrastructure in one path.
                </p>
                <ol className={`list-decimal list-inside space-y-3 ${bodyClass}`}>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Sign up and create a Project.</span>{' '}
                        A Project is the container that owns your runs, generations, environments and members.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Complete the first-run wizard.</span>{' '}
                        It walks you through four honest steps: create a project, connect a model, run your first
                        generation, and optionally wire up Git. You can skip any step; the wizard records exactly
                        what you completed.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Pick a way to start a build.</span>{' '}
                        The Generator offers four entry modes — Prompt, Recipes, Architect and Import.
                    </li>
                </ol>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4 pt-2">
                    {ENTRY_MODES.map((mode) => (
                        <Card key={mode.name} padding="sm" variant="default">
                            <h3 className="font-semibold text-brand-primary">{mode.name}</h3>
                            <p className={`mt-1 text-sm ${secondaryClass}`}>{mode.description}</p>
                        </Card>
                    ))}
                </div>
            </section>

            {/* 2 — Generating Infrastructure */}
            <section id="generating-infrastructure" ref={assignRef('generating-infrastructure')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Generating Infrastructure</h2>
                <p className={bodyClass}>
                    This guide shows you how to go from a prompt to reviewed, downloadable infrastructure code.
                </p>
                <ol className={`list-decimal list-inside space-y-3 ${bodyClass}`}>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Configure a model.</span>{' '}
                        Open Settings → AI Models and choose a cloud AI provider or a local Ollama model. The
                        Generator blocks generation until a model is configured.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Describe what you want.</span>{' '}
                        Enter a prompt in the Generator. Be specific: name the cloud provider, the services, the
                        region and the key configurations.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Choose provider and output type.</span>{' '}
                        Select AWS, GCP or Azure as the cloud provider, and OpenTofu, Docker or Kubernetes as the
                        output type.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Generate.</span>{' '}
                        IaCGenie plans the infrastructure, generates the code and validates it before showing you
                        results.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Review and download.</span>{' '}
                        Inspect and edit the generated files in the editor panel, then download everything as a ZIP.
                        If a change goes sideways, state rollback returns your stack to an earlier version.
                    </li>
                </ol>
                <h3 className={h3Class}>A sample prompt</h3>
                <CodeBlock language="text" code={SAMPLE_PROMPT} />
                <h3 className={h3Class}>Writing effective prompts</h3>
                <ul className={`list-disc list-inside space-y-2 ${secondaryClass}`}>
                    <li>Name the provider, services and region up front.</li>
                    <li>State the configuration you care about (versioning, encryption, sizing) explicitly.</li>
                    <li>One goal per prompt — iterate in follow-up generations rather than stacking unrelated requests.</li>
                </ul>
            </section>

            {/* 3 — Runs & Human Review */}
            <section id="runs-and-reviews" ref={assignRef('runs-and-reviews')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Runs &amp; Human Review</h2>
                <p className={bodyClass}>
                    Every piece of infrastructure work happens in a Run — one end-to-end execution, from prompt to
                    reviewed plan. The Runs board tracks all Runs in your project and groups them by status,
                    including a dedicated bucket for Runs awaiting human review.
                </p>
                <p className={bodyClass}>
                    A Run moves through generation and planning, then pauses in the awaiting-human-review bucket
                    until someone on your team reviews the plan. Nothing reaches your cloud accounts without a
                    person approving it.
                </p>
            </section>

            {/* 4 — Deploying */}
            <section id="deploying" ref={assignRef('deploying')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Deploying</h2>
                <p className={bodyClass}>
                    This guide shows you how to deploy approved generations and track them to completion. Each
                    generation is planned and applied against an Environment — such as dev, staging or prod.
                </p>
                <p className={bodyClass}>
                    The Deployments page lists every deployment. Filter by status or provider to find what you
                    need:
                </p>
                <div className="overflow-x-auto">
                    <table className="w-full text-left text-sm border-collapse">
                        <thead>
                            <tr className="border-b border-slate-300 dark:border-slate-500">
                                <th className="py-2 pr-4 font-semibold text-slate-900 dark:text-slate-50">Filter</th>
                                <th className="py-2 pr-4 font-semibold text-slate-900 dark:text-slate-50">Values</th>
                            </tr>
                        </thead>
                        <tbody className={secondaryClass}>
                            <tr className="border-b border-slate-200 dark:border-slate-700">
                                <td className="py-2 pr-4 font-medium text-slate-900 dark:text-slate-50">Status</td>
                                <td className="py-2 pr-4">{DEPLOYMENT_STATUSES.join(', ')}</td>
                            </tr>
                            <tr className="border-b border-slate-200 dark:border-slate-700">
                                <td className="py-2 pr-4 font-medium text-slate-900 dark:text-slate-50">Provider</td>
                                <td className="py-2 pr-4">AWS, GCP, Azure</td>
                            </tr>
                        </tbody>
                    </table>
                </div>
                <ul className={`list-disc list-inside space-y-2 ${bodyClass}`}>
                    <li>Open any deployment to read its plan and apply logs and inspect its outputs.</li>
                    <li>If a deployment fails, use Retry to run it again from the same page.</li>
                </ul>
            </section>

            {/* 5 — Git Integration */}
            <section id="git-integration" ref={assignRef('git-integration')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Git Integration</h2>
                <p className={bodyClass}>
                    This guide shows you how to connect a repository so generated code can flow into your existing
                    Git-based process. GitHub and GitLab are supported.
                </p>
                <ol className={`list-decimal list-inside space-y-3 ${bodyClass}`}>
                    <li>Open Settings → Git Repositories and connect a GitHub or GitLab repository.</li>
                    <li>Provide an access token. Tokens are stored encrypted.</li>
                    <li>Trigger a sync to push generated code to the connected repository.</li>
                    <li>
                        Watch progress in the sync panel, which reports sync health and recent runs. Runs in
                        progress can be cancelled.
                    </li>
                </ol>
                <p className={bodyClass}>
                    Planned changes are presented as pull-request-style comments with a per-resource diff, so
                    reviewers see exactly what will change before anything is applied.
                </p>
            </section>

            {/* 6 — Team Collaboration */}
            <section id="collaboration" ref={assignRef('collaboration')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Team Collaboration</h2>
                <p className={bodyClass}>
                    Invite teammates from the team management surface (Settings → Team Members). Every member gets
                    exactly one of four roles:
                </p>
                <div className="overflow-x-auto">
                    <table className="w-full text-left text-sm border-collapse">
                        <thead>
                            <tr className="border-b border-slate-300 dark:border-slate-500">
                                <th className="py-2 pr-4 font-semibold text-slate-900 dark:text-slate-50">Role</th>
                                <th className="py-2 pr-4 font-semibold text-slate-900 dark:text-slate-50">What it can do</th>
                            </tr>
                        </thead>
                        <tbody className={secondaryClass}>
                            {ROLES.map((role) => (
                                <tr key={role.value} className="border-b border-slate-200 dark:border-slate-700">
                                    <td className="py-2 pr-4 font-medium text-slate-900 dark:text-slate-50">{role.label}</td>
                                    <td className="py-2 pr-4">{role.blurb}</td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
                <ul className={`list-disc list-inside space-y-2 ${bodyClass}`}>
                    <li>Managing the team requires the Admin role or above.</li>
                    <li>Deploying requires the Member role or above.</li>
                    <li>Billing and deleting a project are reserved for the Owner role.</li>
                </ul>
            </section>

            {/* 7 — Drift Detection */}
            <section id="drift-detection" ref={assignRef('drift-detection')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Drift Detection</h2>
                <p className={bodyClass}>
                    Drift happens when real infrastructure diverges from the declared configuration you deployed.
                    The Drift Inbox collects every finding so your team can triage it.
                </p>
                <ul className={`list-disc list-inside space-y-2 ${bodyClass}`}>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Severity:</span>{' '}
                        findings are ranked {DRIFT_SEVERITIES.join(', ')}.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Triage status:</span>{' '}
                        each finding moves through {DRIFT_STATUSES.join(', ')} as your team works it.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Diff preview:</span>{' '}
                        open a finding to see the attribute-level difference between declared and actual state.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Propose AI fix:</span>{' '}
                        commission a remediation draft for the finding in one click.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Run scan:</span>{' '}
                        queue a fresh probe of your infrastructure from the inbox header.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Alert channels:</span>{' '}
                        configure where drift notifications are delivered.
                    </li>
                </ul>
            </section>

            {/* 8 — Recipes & Architect */}
            <section id="recipes-and-architect" ref={assignRef('recipes-and-architect')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Recipes &amp; Architect</h2>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                    <Card padding="md" variant="default">
                        <h3 className="font-semibold text-brand-primary mb-2">Recipe Gallery</h3>
                        <ul className={`list-disc list-inside space-y-2 text-sm ${secondaryClass}`}>
                            <li>Browse and search community recipes, filtered server-side.</li>
                            <li>My Recipes shows everything you submitted, including pending and rejected items.</li>
                            <li>Rate recipes to help others find good ones.</li>
                            <li>Submissions go through a moderation queue.</li>
                            <li>Instantiate any recipe with one click into a guided design session.</li>
                        </ul>
                    </Card>
                    <Card padding="md" variant="default">
                        <h3 className="font-semibold text-brand-primary mb-2">Architect</h3>
                        <ul className={`list-disc list-inside space-y-2 text-sm ${secondaryClass}`}>
                            <li>Describe a goal and receive multiple concrete architecture proposals.</li>
                            <li>Each proposal renders as an architecture sketch with a monthly price estimate.</li>
                            <li>Best Value and Recommended badges highlight standouts; deltas show cost against the cheapest and most expensive options.</li>
                            <li>Commit a design and it hands off to the Generator, pre-filled.</li>
                        </ul>
                    </Card>
                </div>
            </section>

            {/* 9 — Billing & Usage */}
            <section id="billing-and-usage" ref={assignRef('billing-and-usage')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Billing &amp; Usage</h2>
                <p className={bodyClass}>
                    These plans match the pricing published on the IaCGenie home page:
                </p>
                <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
                    {PLANS.map((plan) => (
                        <Card key={plan.name} padding="md" variant="default">
                            <h3 className="font-semibold text-slate-900 dark:text-slate-50">{plan.name}</h3>
                            <p className="mt-1">
                                <span className="text-2xl font-bold text-brand-primary">{plan.price}</span>
                                {plan.period && (
                                    <span className={`ml-1 text-sm ${secondaryClass}`}>{plan.period}</span>
                                )}
                            </p>
                            <p className={`mt-2 text-sm ${secondaryClass}`}>{plan.description}</p>
                            <ul className={`mt-3 list-disc list-inside space-y-1 text-sm ${secondaryClass}`}>
                                {plan.features.map((feature) => (
                                    <li key={feature}>{feature}</li>
                                ))}
                            </ul>
                        </Card>
                    ))}
                </div>
                <h3 className={h3Class}>Usage, invoices and payment methods</h3>
                <ul className={`list-disc list-inside space-y-2 ${bodyClass}`}>
                    <li>Usage meters show current versus limit for generations, deployments and API calls.</li>
                    <li>The invoice history lists past invoices with downloadable copies.</li>
                    <li>Payment methods are managed from the billing surface.</li>
                </ul>
            </section>

            {/* 10 — Security */}
            <section id="security" ref={assignRef('security')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Security</h2>
                <p className={bodyClass}>Practices you can verify yourself in the product:</p>
                <ul className={`list-disc list-inside space-y-2 ${bodyClass}`}>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Encrypted credentials.</span>{' '}
                        Cloud credentials (Settings → Cloud Credentials) and Git access tokens (Settings → Git
                        Repositories) are stored encrypted.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Auditability.</span>{' '}
                        The Audit Log tab in Settings records activity on your project.
                    </li>
                    <li>
                        <span className="font-semibold text-slate-900 dark:text-slate-50">Offline licensing.</span>{' '}
                        Signed grants are verified locally against your installation — nothing phones home.
                    </li>
                </ul>
            </section>

            {/* 11 — FAQ */}
            <section id="faq" ref={assignRef('faq')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>FAQ</h2>
                <dl className="space-y-4">
                    {FAQ_ITEMS.map((item) => (
                        <div key={item.question}>
                            <dt className="font-semibold text-slate-900 dark:text-slate-50">{item.question}</dt>
                            <dd className={`mt-1 ${secondaryClass}`}>{item.answer}</dd>
                        </div>
                    ))}
                </dl>
            </section>

            {/* 12 — Glossary */}
            <section id="glossary" ref={assignRef('glossary')} className="scroll-mt-24 space-y-4">
                <h2 className={h2Class}>Glossary</h2>
                <p className={bodyClass}>
                    IaCGenie uses five nouns consistently. Older screens sometimes said “workflow”, “pipeline” or
                    “workspace”; the meaning never changed, only the wording.
                </p>
                <dl data-testid="docs-glossary" className="space-y-3">
                    {Object.entries(GLOSSARY).map(([term, definition]) => (
                        <div key={term}>
                            <dt className="font-semibold text-slate-900 dark:text-slate-50">{term}</dt>
                            <dd className={secondaryClass}>{definition}</dd>
                        </div>
                    ))}
                </dl>
            </section>
        </article>
    );

    return (
        <div className="min-h-screen bg-slate-50 dark:bg-slate-700/50 dark:bg-slate-950 transition-colors duration-200">
            <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
                <div className="lg:grid lg:grid-cols-12 lg:gap-8">
                    {/* Sidebar */}
                    <aside className="lg:col-span-3">
                        <nav aria-label="Documentation sections" className="sticky top-24 space-y-1">
                            {DOC_SECTIONS.map((section) => (
                                <a
                                    key={section.id}
                                    href={`#${section.id}`}
                                    className={`block px-3 py-2 rounded-md text-sm font-medium transition-colors ${
                                        activeSection === section.id
                                            ? 'bg-brand-primary-subtle text-brand-primary border-r-2 border-brand-primary'
                                            : 'text-slate-600 dark:text-slate-400 hover:text-brand-primary hover:bg-brand-primary-subtle'
                                    }`}
                                    onClick={(e) => {
                                        e.preventDefault();
                                        document.getElementById(section.id)?.scrollIntoView({ behavior: 'smooth' });
                                    }}
                                >
                                    {section.title}
                                </a>
                            ))}
                        </nav>
                    </aside>

                    {/* Main content */}
                    <div className="lg:col-span-9 mt-8 lg:mt-0">
                        <div className="bg-white dark:bg-slate-900 rounded-lg shadow-sm border border-slate-200 dark:border-slate-800 p-6 sm:p-8">
                            <DocsContent />
                        </div>
                    </div>
                </div>
            </div>
        </div>
    );
};

export default DocsPage;
