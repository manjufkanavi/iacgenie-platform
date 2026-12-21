// SPDX-License-Identifier: MPL-2.0
/**
 * T4 — SecurityPanel unit tests: finding rows (severity + chip from the shared
 * diagnosticsMarkers mappers), Fix-with-AI / Ignore / go-to-line wiring, and
 * the honest empty + disabled states. Fixtures match the real SecurityFinding
 * shape (backend Finding.to_dict via POST /api/tofu/<sid>/security).
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import SecurityPanel, { securityFindingKey } from '../ui/ide/SecurityPanel';
import type { SecurityFinding } from '../ui/diagnosticsMarkers';

const FIXTURES: SecurityFinding[] = [
  {
    scanner: 'checkov',
    check_id: 'CKV2_AWS_5',
    severity: 'HIGH',
    file: 'main.tf',
    line: 12,
    message: 'Ensure that S3 Bucket has attached an S3 public access block.',
  },
  {
    scanner: 'trivy',
    check_id: 'CVE-2023-0001',
    severity: 'CRITICAL',
    file: 'modules/net/main.tf',
    line: 40,
    message: 'Public egress allowed on 0.0.0.0/0.',
  },
  {
    scanner: 'checkov',
    check_id: 'CKV_AWS_20',
    severity: 'MEDIUM',
    file: null,
    line: null,
    message: 'S3 bucket has no default encryption.',
  },
  {
    scanner: 'trivy',
    check_id: 'CVE-2023-9999',
    severity: 'LOW',
    file: 'outputs.tf',
    line: 3,
    message: 'Minor version drift in provider constraint.',
  },
];

const renderPanel = (overrides: Partial<React.ComponentProps<typeof SecurityPanel>> = {}) => {
  const props: React.ComponentProps<typeof SecurityPanel> = {
    findings: FIXTURES,
    onFix: vi.fn(),
    onGoToLine: vi.fn(),
    ignoredKeys: new Set<string>(),
    onIgnore: vi.fn(),
    ...overrides,
  };
  render(<SecurityPanel {...props} />);
  return props;
};

describe('SecurityPanel (T4)', () => {
  it('renders one row per finding with severity badge + source chip', () => {
    renderPanel();
    expect(screen.getByTestId('security-panel')).toBeInTheDocument();
    const rows = screen.getAllByTestId('security-finding');
    expect(rows).toHaveLength(FIXTURES.length);

    // Severity badges reflect the raw server vocabulary.
    expect(screen.getByText('CRITICAL')).toBeInTheDocument();
    expect(screen.getByText('HIGH')).toBeInTheDocument();
    expect(screen.getByText('MEDIUM')).toBeInTheDocument();
    expect(screen.getByText('LOW')).toBeInTheDocument();

    // Source chips follow the shared `scanner · CHECK_ID` convention.
    expect(screen.getByText('checkov · CKV2_AWS_5')).toBeInTheDocument();
    expect(screen.getByText('trivy · CVE-2023-0001')).toBeInTheDocument();

    // Messages + file:line locators are shown verbatim.
    expect(
      screen.getByText('Ensure that S3 Bucket has attached an S3 public access block.')
    ).toBeInTheDocument();
    expect(screen.getByText('main.tf:12')).toBeInTheDocument();
    expect(screen.getByText('modules/net/main.tf:40')).toBeInTheDocument();
  });

  it('summarizes counts per scanner tile from the findings', () => {
    renderPanel();
    const checkov = screen.getByTestId('security-tile-checkov');
    const trivy = screen.getByTestId('security-tile-trivy');
    expect(checkov).toHaveTextContent('2'); // CKV2_AWS_5 + CKV_AWS_20
    expect(trivy).toHaveTextContent('2'); // CVE-2023-0001 + CVE-2023-9999
  });

  it('"✦ Fix with AI" calls onFix with that exact finding', async () => {
    const user = userEvent.setup();
    const props = renderPanel();
    const rows = screen.getAllByTestId('security-finding');
    await user.click(screen.getAllByText('✦ Fix with AI')[1]); // trivy CRITICAL row
    expect(props.onFix).toHaveBeenCalledTimes(1);
    expect(props.onFix).toHaveBeenCalledWith(FIXTURES[1]);
    expect(rows).toHaveLength(FIXTURES.length);
  });

  it('Ignore calls onIgnore(key) and marks the row ignored on re-render', async () => {
    const user = userEvent.setup();
    const key = securityFindingKey(FIXTURES[0]);
    expect(key).toBe('checkov:CKV2_AWS_5:main.tf:12');

    const onIgnore = vi.fn();
    const { unmount } = render(
      <SecurityPanel
        findings={FIXTURES}
        onFix={vi.fn()}
        onGoToLine={vi.fn()}
        ignoredKeys={new Set<string>()}
        onIgnore={onIgnore}
      />
    );
    await user.click(screen.getAllByText('Ignore')[0]);
    expect(onIgnore).toHaveBeenCalledTimes(1);
    expect(onIgnore).toHaveBeenCalledWith(key);
    unmount();

    // With the key present in ignoredKeys the row is struck through, not removed.
    render(
      <SecurityPanel
        findings={FIXTURES}
        onFix={vi.fn()}
        onGoToLine={vi.fn()}
        ignoredKeys={new Set([key])}
        onIgnore={onIgnore}
      />
    );
    const rows = screen.getAllByTestId('security-finding');
    const ignoredRow = rows.find((row) => row.getAttribute('data-ignored') === 'true');
    expect(ignoredRow).toBeDefined();
    expect(ignoredRow!.querySelector('[data-testid="security-chip"]')).toHaveStyle({
      textDecoration: 'line-through',
    });
    // The ignored chip flips to "Unignore"; every finding still rendered.
    expect(screen.getByText('Unignore')).toBeInTheDocument();
    expect(rows).toHaveLength(FIXTURES.length);
  });

  it('go-to-line calls onGoToLine; position-less findings cannot jump', async () => {
    const user = userEvent.setup();
    const props = renderPanel();
    const rows = screen.getAllByTestId('security-finding');
    // Row index 2 (CKV_AWS_20) has no file → its go-to-line button is disabled.
    const goToButtons = screen.getAllByText('Go to line');
    expect(goToButtons[2]).toBeDisabled();
    await user.click(goToButtons[0]);
    expect(props.onGoToLine).toHaveBeenCalledTimes(1);
    expect(props.onGoToLine).toHaveBeenCalledWith(FIXTURES[0]);
    expect(rows).toHaveLength(FIXTURES.length);
  });

  it('renders the honest empty state when findings=[] and not running', () => {
    renderPanel({ findings: [] });
    expect(screen.getByTestId('security-panel')).toBeInTheDocument();
    expect(screen.queryByTestId('security-finding')).not.toBeInTheDocument();
    expect(screen.getByTestId('security-empty')).toHaveTextContent(/no security findings/i);
  });

  it('renders the disabled note ("security scanning disabled") when disabled=true', () => {
    renderPanel({ disabled: true, findings: [] });
    expect(screen.getByTestId('security-disabled')).toHaveTextContent(
      'security scanning disabled'
    );
    expect(screen.queryByTestId('security-finding')).not.toBeInTheDocument();
  });

  it('scanStatus="off" is treated as the disabled case too', () => {
    renderPanel({ scanStatus: 'off', findings: [] });
    expect(screen.getByTestId('security-disabled')).toHaveTextContent(
      'security scanning disabled'
    );
  });
});
