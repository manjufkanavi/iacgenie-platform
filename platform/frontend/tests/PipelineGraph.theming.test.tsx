// SPDX-License-Identifier: MPL-2.0
/**
 * P3b (t_09bd9ab0) — PipelineGraph must render unchanged under both themes.
 * Theming is purely the [data-theme] token layer (styles/theme.css repoints
 * the --pg-* variables); jsdom does not resolve CSS custom properties, so the
 * contract checked here is the attribute + intact render.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { render } from '@testing-library/react';
import PipelineGraph from '../ui/PipelineGraph';
import type { PipelineGraphProps } from '../ui/PipelineGraph';
import type { TofuStage } from '../ui/TofuWorkflowStatusBar';

const STAGES: TofuStage[] = ['format', 'init', 'validate', 'security', 'plan', 'apply'].map(
  (id) => ({ id, label: id, status: 'idle' }),
);

const props: PipelineGraphProps = {
  stages: STAGES,
  isExecuting: false,
  onRunWorkflow: vi.fn(),
  onRunStage: vi.fn(),
  onFixWithAi: vi.fn(),
};

afterEach(() => {
  document.documentElement.removeAttribute('data-theme');
});

describe.each(['dark', 'light'] as const)('PipelineGraph under data-theme="%s"', (theme) => {
  it('renders the graph root with the theme attribute active', () => {
    document.documentElement.setAttribute('data-theme', theme);
    const { container } = render(<PipelineGraph {...props} />);

    expect(container.querySelector('.pipeline-graph')).not.toBeNull();
    expect(document.documentElement.getAttribute('data-theme')).toBe(theme);
    // Node cards survive the themed render.
    expect(container.querySelectorAll('.pg-node-card').length).toBe(STAGES.length);
  });
});