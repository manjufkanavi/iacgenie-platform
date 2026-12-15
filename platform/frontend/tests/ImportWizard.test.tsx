// SPDX-License-Identifier: MPL-2.0
/**
 * F6.6 — the brownfield import wizard's honesty contract.
 *
 * Pins the five-step spine, the ARN gate, the tri-state inventory (an IAM row is
 * flagged, a rejected call is an ERROR, an empty scan is EMPTY — never both), the
 * selection gate on Continue, the guards-defaults-on review step and the adopt
 * success screen's follow-up doors. Everything remote is mocked at the service.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

// The store is mocked wholesale: the real module hits localStorage/network on import.
const projectCtx = vi.hoisted(() => ({ currentProjectId: 'proj-1' as string | null }));

vi.mock('../store/useProjectStore', () => ({
  // Supports both `useProjectStore(selector)` and the bare `useProjectStore()`.
  useProjectStore: (selector?: (state: { currentProjectId: string | null }) => unknown) => {
    const snapshot = { currentProjectId: projectCtx.currentProjectId };
    return selector ? selector(snapshot) : snapshot;
  },
}));

const createImportSession = vi.fn();
const getImportSession = vi.fn();
const getImportInventory = vi.fn();
const updateSelection = vi.fn();
const startGenerate = vi.fn();
const getImportArtifacts = vi.fn();
const adoptImportSession = vi.fn();

vi.mock('../importService', () => ({
  importService: {
    createImportSession: (...args: unknown[]) => createImportSession(...args),
    getImportSession: (...args: unknown[]) => getImportSession(...args),
    getImportInventory: (...args: unknown[]) => getImportInventory(...args),
    updateSelection: (...args: unknown[]) => updateSelection(...args),
    startGenerate: (...args: unknown[]) => startGenerate(...args),
    getImportArtifacts: (...args: unknown[]) => getImportArtifacts(...args),
    adoptImportSession: (...args: unknown[]) => adoptImportSession(...args),
  },
}));

import ImportWizardPage, {
  STEP_ORDER,
  isValidRoleArn,
  mapResidualToDiffResources,
} from '../pages/ImportWizardPage';
import type { AdoptResult, ImportSession, InventoryItem } from '../importService';

const SESSION_ID = 'impsess-0f9e8d7c6b5a';
const VALID_ARN = 'arn:aws:iam::123456789012:role/import-role';

const ADOPT_RESULT: AdoptResult = {
  repo_ref: 'https://gitea.internal/iacgenie/payments',
  branch: 'migration/import-impsess',
  state_version_before: 4,
  state_version_after: 5,
  guards: { prevent_destroy: true, ignore_changes_all: true },
};

const makeSession = (overrides: Partial<ImportSession> = {}): ImportSession => ({
  id: SESSION_ID,
  project_id: 'proj-1',
  status: 'pending',
  created_at: '2026-12-01T10:00:00Z',
  ...overrides,
});

const makeItem = (overrides: Partial<InventoryItem> = {}): InventoryItem => ({
  id: 'inv-1',
  service: 'ec2',
  resource_type: 'aws_instance',
  cloud_id: 'i-0abc123',
  tags: { Name: 'ledger-api' },
  selected: true,
  ...overrides,
});

const renderWizard = () =>
  render(
    <MemoryRouter>
      <ImportWizardPage />
    </MemoryRouter>
  );

const fillValidCredentials = (): void => {
  fireEvent.change(screen.getByLabelText('AWS role ARN'), { target: { value: VALID_ARN } });
  fireEvent.change(screen.getByLabelText('Regions'), { target: { value: 'us-east-1, eu-west-1,' } });
};

/** CONNECT -> DISCOVER: waits until the connect panel is replaced by the inventory step. */
const reachDiscover = async (): Promise<void> => {
  renderWizard();
  fillValidCredentials();
  fireEvent.click(screen.getByTestId('import-primary-action'));
  await waitFor(() => expect(getImportInventory).toHaveBeenCalledTimes(1));
  await waitFor(() =>
    expect(screen.queryByTestId('import-step-panel-connect')).not.toBeInTheDocument()
  );
};

/** CONNECT -> DISCOVER (populated) -> GENERATE -> (auto) REVIEW. */
const reachReview = async (): Promise<void> => {
  getImportInventory.mockResolvedValue({ items: [makeItem()] });
  await reachDiscover();
  await waitFor(() => expect(screen.getByTestId('import-inventory-table')).toBeInTheDocument());
  fireEvent.click(screen.getByTestId('import-primary-action'));
  await waitFor(() => expect(updateSelection).toHaveBeenCalled());
  await waitFor(() => expect(screen.getByTestId('import-step-panel-review')).toBeInTheDocument());
};

describe('pages/ImportWizardPage — pure helpers', () => {
  it('keeps the five steps in migration order', () => {
    expect(STEP_ORDER).toEqual(['connect', 'discover', 'generate', 'review', 'adopt']);
  });

  it('accepts only a well-formed IAM role ARN', () => {
    expect(isValidRoleArn(VALID_ARN)).toBe(true);
    expect(isValidRoleArn('arn:aws:iam::123456789012:role/path.nested/import+role')).toBe(true);
    expect(isValidRoleArn('')).toBe(false);
    expect(isValidRoleArn('import-role')).toBe(false);
    expect(isValidRoleArn('arn:aws:s3:::bucket')).toBe(false);
    expect(isValidRoleArn('arn:aws:iam::abc:role/x')).toBe(false);
  });

  it('maps only NON-ZERO residual counts onto diff rows', () => {
    expect(mapResidualToDiffResources(null)).toEqual([]);
    expect(mapResidualToDiffResources({ create: 0, update: 0, destroy: 0 })).toEqual([]);

    const rows = mapResidualToDiffResources({ create: 3, update: 0, destroy: 1 }, SESSION_ID);
    expect(rows.map((row) => row.address)).toEqual([
      `residual.import.${SESSION_ID}.create`,
      `residual.import.${SESSION_ID}.destroy`,
    ]);
    expect(rows[0]).toMatchObject({ type: 'import_block', name: 'create', action: 'create', provider: 'aws' });
    expect(rows[1]).toMatchObject({ name: 'destroy', action: 'destroy' });
    // Without a session id the address still identifies itself honestly.
    expect(mapResidualToDiffResources({ create: 1, update: 0, destroy: 0 })[0].address).toBe(
      'residual.import.session.create'
    );
  });
});

describe('pages/ImportWizardPage', () => {
  beforeEach(() => {
    projectCtx.currentProjectId = 'proj-1';
    createImportSession.mockReset().mockResolvedValue(makeSession());
    getImportSession.mockReset().mockResolvedValue(makeSession({ status: 'discovering' }));
    getImportInventory.mockReset().mockResolvedValue({ items: [] });
    updateSelection.mockReset().mockResolvedValue(undefined);
    startGenerate.mockReset().mockResolvedValue(makeSession({ status: 'generating' }));
    getImportArtifacts.mockReset().mockResolvedValue({ artifacts: [] });
    adoptImportSession.mockReset().mockResolvedValue(ADOPT_RESULT);
  });

  it('renders the headline and all five step labels', () => {
    renderWizard();

    expect(screen.getByRole('heading', { level: 1, name: 'Import existing infrastructure' })).toBeInTheDocument();
    expect(screen.getByText(/Brownfield migration: discover live AWS resources/)).toBeInTheDocument();

    STEP_ORDER.forEach((step) => {
      expect(screen.getByTestId(`import-step-tab-${step}`)).toBeInTheDocument();
    });
    ['Connect', 'Discover', 'Generate', 'Review', 'Adopt'].forEach((label) => {
      expect(screen.getByText(label)).toBeInTheDocument();
    });
  });

  it('asks for a project before anything else when none is bound', () => {
    projectCtx.currentProjectId = null;
    renderWizard();

    expect(screen.getByText('Pick a project first — import sessions are bound to a project')).toBeInTheDocument();
    expect(screen.getByTestId('import-primary-action')).toBeDisabled();
  });

  it('refuses to open a session for an invalid role ARN', () => {
    renderWizard();

    fireEvent.change(screen.getByLabelText('AWS role ARN'), { target: { value: 'not-a-role-arn' } });
    fireEvent.click(screen.getByTestId('import-primary-action'));

    expect(
      screen.getByText('Enter a valid IAM role ARN, e.g. arn:aws:iam::123456789012:role/import-role')
    ).toBeInTheDocument();
    expect(createImportSession).not.toHaveBeenCalled();
    expect(screen.getByTestId('import-step-panel-connect')).toBeInTheDocument();
  });

  it('creates the session with the parsed region list', async () => {
    await reachDiscover();

    expect(createImportSession).toHaveBeenCalledTimes(1);
    expect(createImportSession).toHaveBeenCalledWith(
      'proj-1',
      expect.objectContaining({ role_arn: VALID_ARN, regions: ['us-east-1', 'eu-west-1'] })
    );
  });

  it('flags an IAM row with the rough-edges warning', async () => {
    getImportInventory.mockResolvedValue({
      items: [
        makeItem({ id: 'inv-iam', service: 'iam', resource_type: 'aws_iam_role', cloud_id: 'ops-role' }),
        makeItem(),
      ],
    });

    await reachDiscover();
    await waitFor(() => expect(screen.getByTestId('import-inventory-table')).toBeInTheDocument());

    const chip = screen.getByTestId('import-rough-edges-inv-iam');
    expect(chip).toHaveTextContent('rough edges');
    expect(chip).toHaveAttribute(
      'title',
      'IAM resources rarely map cleanly to generated config — roles, policies and instance profiles usually need manual cleanup.'
    );
  });

  it('shows an error with Retry — not an empty state — when discovery fails', async () => {
    getImportInventory.mockRejectedValue(new Error('Could not load discovered inventory: HTTP 502'));

    await reachDiscover();

    await waitFor(() => expect(screen.getByTestId('import-discover-error')).toBeInTheDocument());
    expect(screen.getByText('Could not load discovered inventory: HTTP 502')).toBeInTheDocument();
    expect(screen.queryByText('Nothing discovered yet')).not.toBeInTheDocument();

    getImportInventory.mockResolvedValue({ items: [makeItem()] });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(getImportInventory).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByTestId('import-inventory-table')).toBeInTheDocument());
  });

  it('separates "nothing discovered" from a failure', async () => {
    getImportInventory.mockResolvedValue({ items: [] });

    await reachDiscover();

    await waitFor(() => expect(screen.getByText('Nothing discovered yet')).toBeInTheDocument());
    expect(
      screen.getByText('The scanner found no resources in the selected regions.')
    ).toBeInTheDocument();
    expect(screen.queryByTestId('import-discover-error')).not.toBeInTheDocument();
    expect(screen.queryByTestId('import-inventory-table')).not.toBeInTheDocument();
  });

  it('gates Continue on at least one selected resource', async () => {
    getImportInventory.mockResolvedValue({ items: [makeItem({ selected: false })] });

    await reachDiscover();
    await waitFor(() => expect(screen.getByTestId('import-inventory-table')).toBeInTheDocument());

    expect(screen.getByText('0 of 1 resources selected')).toBeInTheDocument();
    expect(screen.getByTestId('import-primary-action')).toBeDisabled();

    fireEvent.click(screen.getByTestId('import-row-checkbox-inv-1'));

    expect(screen.getByText('1 of 1 resources selected')).toBeInTheDocument();
    expect(screen.getByTestId('import-primary-action')).toBeEnabled();
  });

  it('defaults both adoption guards to ON at review', async () => {
    getImportSession.mockResolvedValue(makeSession({ status: 'review_ready' }));
    getImportArtifacts.mockResolvedValue({
      artifacts: [],
      residual_summary: { create: 2, update: 1, destroy: 0 },
    });

    await reachReview();

    expect(screen.getByLabelText('prevent_destroy = true')).toBeChecked();
    expect(screen.getByLabelText('ignore_changes = all')).toBeChecked();
    expect(
      screen.getByText(/Imports are never auto-applied\. Adoption commits to a migration branch/)
    ).toBeInTheDocument();
  });

  it('lands on the celebration screen with next-action buttons', async () => {
    getImportSession.mockResolvedValue(makeSession({ status: 'review_ready' }));
    await reachReview();

    // Adoption flips the session to `adopted`; the wizard learns that by polling.
    getImportSession.mockResolvedValue(makeSession({ status: 'adopted' }));
    fireEvent.click(screen.getByTestId('import-primary-action'));
    await waitFor(() => expect(screen.getByTestId('import-adopt-dialog')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('import-confirm-adopt'));
    await waitFor(() => expect(adoptImportSession).toHaveBeenCalledTimes(1));
    expect(adoptImportSession).toHaveBeenCalledWith(
      SESSION_ID,
      expect.objectContaining({
        branch_name: `migration/import-${SESSION_ID.slice(0, 8)}`,
        guards: { prevent_destroy: true, ignore_changes_all: true },
      })
    );

    await waitFor(() => expect(screen.getByTestId('import-adopt-success')).toBeInTheDocument());
    expect(
      screen.getByRole('heading', { level: 2, name: 'Infrastructure adopted successfully!' })
    ).toBeInTheDocument();
    expect(screen.getByTestId('import-adopt-success-subtext')).toBeInTheDocument();

    expect(screen.getByTestId('import-open-workspace')).toBeInTheDocument();
    expect(screen.getByTestId('import-deploy-now')).toBeInTheDocument();
    expect(screen.getByTestId('import-connect-git-repo')).toBeInTheDocument();
  });

  it('reports a stalled generation and still offers a way out', async () => {
    getImportInventory.mockResolvedValue({ items: [makeItem()] });
    getImportSession.mockRejectedValue(new Error('Could not load import session: HTTP 503'));

    await reachDiscover();
    fireEvent.click(screen.getByTestId('import-primary-action'));

    await waitFor(() => expect(screen.getByTestId('import-generate-error')).toBeInTheDocument());
    expect(screen.getByText('Could not load import session: HTTP 503')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Back to review' }));
    await waitFor(() => expect(screen.getByTestId('import-step-panel-review')).toBeInTheDocument());
  });

  it('starts over from a cleared form after a successful adoption', async () => {
    getImportSession.mockResolvedValue(makeSession({ status: 'review_ready' }));
    await reachReview();

    getImportSession.mockResolvedValue(makeSession({ status: 'adopted' }));
    fireEvent.click(screen.getByTestId('import-primary-action'));
    await waitFor(() => expect(screen.getByTestId('import-adopt-dialog')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('import-confirm-adopt'));
    await waitFor(() => expect(screen.getByTestId('import-adopt-success')).toBeInTheDocument());

    fireEvent.click(screen.getByRole('button', { name: 'Start another import' }));

    expect(screen.getByTestId('import-step-panel-connect')).toBeInTheDocument();
    expect(screen.getByLabelText('AWS role ARN')).toHaveValue('');
    expect(screen.getByLabelText('Regions')).toHaveValue('us-east-1');
    expect(screen.getByTestId('import-step-tab-adopt')).toBeDisabled();
  });
});
