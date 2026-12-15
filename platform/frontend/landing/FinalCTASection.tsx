// SPDX-License-Identifier: MPL-2.0
import React from 'react';
import Button from '../ui/Button';

interface FinalCTASectionProps {
  title?: string;
  subtitle?: string[];
  primaryCTA?: { text: string; onClick?: () => void };
  secondaryCTA?: { text: string; onClick?: () => void };
  tertiaryLink?: { text: string; href?: string; onClick?: () => void };
  showToast?: (message: string, type?: 'success' | 'info' | 'warning') => void;
}

const FinalCTASection: React.FC<FinalCTASectionProps> = ({
  title = 'Ready to Transform Your Infrastructure Workflow?',
  subtitle = [
    'Start building today. No credit card required.',
    '14-day free trial on all paid plans.',
  ],
  primaryCTA = { text: 'Create Free Account', onClick: () => {} },
  secondaryCTA = { text: 'Schedule Demo →', onClick: () => {} },
  tertiaryLink = { text: 'Talk to Sales →', onClick: () => {} },
  showToast,
}) => {
  const handleTryDemoClick = () => {
    // Navigate to generator with a starter prompt instead of dead toast
    window.location.hash = '#/generator';
  };

  return (
    <section className="py-20 bg-white dark:bg-slate-950 border-y border-slate-200 dark:border-slate-800">
      <div className="relative overflow-hidden bg-gradient-to-br from-slate-50 to-white dark:from-slate-900/50 dark:to-slate-950 border border-slate-200 dark:border-slate-800 rounded-xl p-12 text-center max-w-4xl mx-auto shadow-sm">
        {/* UX-R6 — ambient brand mesh, same recipe as the hero/auth shell. */}
        <div
          aria-hidden="true"
          data-testid="cta-brand-mesh"
          className="pointer-events-none absolute inset-0 opacity-[0.10] dark:opacity-[0.22] [background-image:radial-gradient(circle_at_50%_0%,var(--color-brand-primary),transparent_60%),radial-gradient(circle_at_15%_85%,#6366f1,transparent_55%)]"
        />
        <div className="relative">
          <h2 className="text-3xl md:text-4xl font-extrabold text-slate-900 dark:text-slate-50 tracking-tight mb-6">{title}</h2>

          <ul className="mb-8">
            {subtitle.map((item, index) => (
              <li key={index} className="text-slate-600 dark:text-slate-400 mb-2 last:mb-0 font-medium">{item}</li>
            ))}
          </ul>

          <div className="flex flex-col sm:flex-row gap-4 justify-center items-center">
            <Button
              onClick={primaryCTA.onClick}
              size="lg"
              className="px-8 py-4 text-base ring-2 ring-brand-primary-border"
            >
              {primaryCTA.text}
            </Button>

            {secondaryCTA && (
              <Button
                onClick={secondaryCTA.onClick}
                variant="secondary"
                size="lg"
                className="px-8 py-4 text-base"
              >
                {secondaryCTA.text}
              </Button>
            )}
          </div>

          <div className="mt-6">
            <button
              onClick={handleTryDemoClick}
              className="text-brand-primary hover:text-brand-primary/80 font-bold hover:underline transition-colors max-md:min-h-[44px] max-md:flex max-md:items-center max-md:justify-center"
            >
              Try Interactive Demo
            </button>
          </div>

          {tertiaryLink && (
            <button
              onClick={tertiaryLink.onClick}
              className="text-brand-primary hover:text-orange-600 font-bold mt-6 inline-block hover:underline transition-colors max-md:min-h-[44px] max-md:flex max-md:items-center"
            >
              {tertiaryLink.text}
            </button>
          )}
        </div>
      </div>
    </section>
  );
};

export default FinalCTASection;
