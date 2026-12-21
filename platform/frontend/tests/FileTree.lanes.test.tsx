// SPDX-License-Identifier: MPL-2.0
/**
 * T2 \u2014 FileTree lane-grouped Explorer tree (IDE Pro) tests.
 *
 * Contract:
 *  - grouped=false (default) renders the LEGACY structure (default-off guard:
 *    no data-testid="file-lane" anywhere, plain folder/file rows).
 *  - grouped=true buckets files into tool lanes; inactive CM lanes dim +
 *    carry the "not generated" tagline; OpenTofu lane is always active.
 *  - Per-file selection behavior is identical in both modes.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import FileTree from '../FileTree';
import type { GeneratedFile } from '../types';

const MAIN_TF: GeneratedFile = {
  name: 'tofu/main.tf',
  language: 'hcl',
  content: 'resource "aws_s3_bucket" "b" {}',
};
const TFVARS: GeneratedFile = {
  name: 'tofu/variables.tfvars',
  language: 'hcl',
  content: 'env = "prod"',
};
const SITE_YML: GeneratedFile = {
  name: 'ansible/site.yml',
  language: 'yaml',
  content: '- hosts: web\n  tasks:\n    - name: install nginx\n      ansible.builtin.apt: name=nginx',
};
const INVENTORY: GeneratedFile = {
  name: 'ansible/inventory.ini',
  language: 'ini',
  content: '[web]\nhost1 ansible_host=10.0.0.1',
};
const RECIPE_RB: GeneratedFile = {
  name: 'chef/recipe.rb',
  language: 'ruby',
  content: "service 'nginx' do\n  action [:enable, :start]\nend",
};
const INIT_PP: GeneratedFile = {
  name: 'puppet/init.pp',
  language: 'puppet',
  content: 'class profile::web {\n  service { "nginx": ensure => running }\n}',
};

const FILES: GeneratedFile[] = [MAIN_TF, TFVARS, SITE_YML, INVENTORY, RECIPE_RB, INIT_PP];

describe('FileTree \u2014 legacy mode (grouped default false)', () => {
  it('renders the SAME flat folder/file structure as before (no lanes)', () => {
    const onFileSelect = vi.fn();
    const { container } = render(
      <FileTree files={FILES} onFileSelect={onFileSelect} selectedFile={null} />
    );

    // Default-off proof: zero lane roots rendered.
    expect(container.querySelectorAll('[data-testid="file-lane"]')).toHaveLength(0);

    // Legacy structure: "Project Files" heading + top-level folder rows.
    expect(screen.getByText('Project Files')).toBeInTheDocument();
    for (const folder of ['tofu', 'ansible', 'chef', 'puppet']) {
      expect(screen.getByText(folder)).toBeInTheDocument();
    }

    // Files render by their leaf name (folders open by default in legacy mode).
    for (const leaf of ['main.tf', 'variables.tfvars', 'site.yml', 'inventory.ini', 'recipe.rb', 'init.pp']) {
      expect(screen.getByText(leaf)).toBeInTheDocument();
    }

    // Legacy selection behavior intact.
    fireEvent.click(screen.getByText('main.tf'));
    expect(onFileSelect).toHaveBeenCalledWith(MAIN_TF);
  });

  it('explicit grouped={false} also renders legacy structure', () => {
    const onFileSelect = vi.fn();
    const { container } = render(
      <FileTree files={FILES} onFileSelect={onFileSelect} selectedFile={null} grouped={false} cmTool="ansible" />
    );
    expect(container.querySelectorAll('[data-testid="file-lane"]')).toHaveLength(0);
    expect(screen.getByText('main.tf')).toBeInTheDocument();
  });
});

describe('FileTree \u2014 grouped lane mode', () => {
  it('renders one file-lane root per tool lane with data-testid="file-lane"', () => {
    render(<FileTree files={FILES} onFileSelect={vi.fn()} selectedFile={null} grouped cmTool="ansible" />);
    const lanes = screen.getAllByTestId('file-lane');
    // OpenTofu + Ansible + Chef + Puppet (all 6 files classify into the 4 lanes).
    expect(lanes).toHaveLength(4);
    for (const tool of ['opentofu', 'ansible', 'chef', 'puppet']) {
      expect(screen.getByTestId(`file-lane-${tool}`)).toBeInTheDocument();
    }
  });

  it('groups files: OpenTofu .tf/.tfvars, Ansible playbook+inventory, Chef .rb, Puppet .pp', () => {
    render(<FileTree files={FILES} onFileSelect={vi.fn()} selectedFile={null} grouped cmTool="ansible" />);

    const tofuLane = screen.getByTestId('file-lane-opentofu').closest('[data-testid="file-lane"]') as HTMLElement;
    expect(within(tofuLane).getByText('main.tf')).toBeInTheDocument();
    expect(within(tofuLane).getByText('variables.tfvars')).toBeInTheDocument();
    expect(within(tofuLane).getByText('2 files')).toBeInTheDocument();

    const ansibleLane = screen.getByTestId('file-lane-ansible').closest('[data-testid="file-lane"]') as HTMLElement;
    expect(within(ansibleLane).getByText('site.yml')).toBeInTheDocument();
    expect(within(ansibleLane).getByText('inventory.ini')).toBeInTheDocument();
    expect(within(ansibleLane).getByText('2 files')).toBeInTheDocument();
  });

  it('cmTool=ansible keeps OpenTofu + Ansible active; Chef/Puppet dim with "not generated"', () => {
    render(<FileTree files={FILES} onFileSelect={vi.fn()} selectedFile={null} grouped cmTool="ansible" />);

    const activeLane = (tool: string) =>
      screen.getByTestId(`file-lane-${tool}`).closest('[data-testid="file-lane"]') as HTMLElement;

    // OpenTofu lane is always active (infra track) even though cmTool=ansible.
    expect(activeLane('opentofu')).not.toHaveAttribute('data-dim');
    expect(activeLane('ansible')).not.toHaveAttribute('data-dim');

    // Inactive CM lanes: dim styling (.lane.dim parity) + "not generated" tagline.
    expect(activeLane('chef')).toHaveAttribute('data-dim', 'true');
    expect(activeLane('puppet')).toHaveAttribute('data-dim', 'true');
    expect(activeLane('chef')).toHaveClass('opacity-60');
    expect(activeLane('puppet')).toHaveClass('opacity-60');
    const taglines = screen.getAllByText('not generated');
    expect(taglines).toHaveLength(2);
  });

  it('OpenTofu lane stays active even when no CM tool is elected', () => {
    render(<FileTree files={FILES} onFileSelect={vi.fn()} selectedFile={null} grouped />);
    expect(screen.getByTestId('file-lane-opentofu').closest('[data-testid="file-lane"]')).not.toHaveAttribute('data-dim');
    // No election \u2192 no CM lane dims (nothing is "not generated").
    expect(screen.queryAllByText('not generated')).toHaveLength(0);
  });

  it('file click still calls onFileSelect with the correct file', async () => {
    const onFileSelect = vi.fn();
    render(
      <FileTree
        files={FILES}
        onFileSelect={onFileSelect}
        selectedFile={null}
        grouped
        cmTool="ansible"
      />
    );

    await userEvent.click(screen.getByText('main.tf'));
    expect(onFileSelect).toHaveBeenCalledWith(MAIN_TF);

    await userEvent.click(screen.getByText('site.yml'));
    expect(onFileSelect).toHaveBeenCalledWith(SITE_YML);

    expect(onFileSelect).toHaveBeenCalledTimes(2);
  });

  it('selectedFile highlight behavior carries over to lane files', () => {
    render(
      <FileTree
        files={FILES}
        onFileSelect={vi.fn()}
        selectedFile={MAIN_TF}
        grouped
        cmTool="ansible"
      />
    );
    expect(screen.getByText('main.tf').closest('button')).toHaveClass('border-orange-500');
  });
});
