// SPDX-License-Identifier: MPL-2.0
/**
 * ST-6 \u2014 cloud credentials: edit without re-secrets, ASIA temp keys accepted.
 *
 * Pins three behaviours of forms/CloudCredentialsForm.tsx:
 *   1. CREATE still requires secrets and validates the AWS key shape, but now
 *      accepts ASIA* temporary keys (LocalStack/sim workflows).
 *   2. EDIT never requires credential fields: blanks render the stored-keep
 *      placeholder and are OMITTED from the submitted payload (the backend
 *      merges them server-side instead of wiping).
 *   3. The same rule applies uniformly across aws/gcp/azure branches.
 *
 * Style conventions follow tests/ModalUnification.test.tsx.
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import CloudCredentialsForm from '../forms/CloudCredentialsForm';
import { useAppStore } from '../store/useAppStore';

const STORED_PLACEHOLDER = 'Stored \u2014 leave blank to keep current';

beforeEach(() => {
  vi.clearAllMocks();
  useAppStore.setState({ currentProject: null, projects: [] });
});

const fillCreate = async (overrides: Record<string, string> = {}) => {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText(/credentials name/i), overrides.name ?? 'prod');
  await user.type(screen.getByLabelText(/default region/i), overrides.region ?? 'us-east-1');
  if (overrides.accessKeyId !== undefined) {
    await user.type(screen.getByLabelText(/aws access key id/i), overrides.accessKeyId);
  }
  if (overrides.secretAccessKey !== undefined) {
    await user.type(screen.getByLabelText(/aws secret access key/i), overrides.secretAccessKey);
  }
};

describe('ST-6 CloudCredentialsForm \u2014 create flow keeps strict validation', () => {
  it('create requires the secret access key', async () => {
    const onSubmit = vi.fn();
    render(<CloudCredentialsForm onSubmit={onSubmit} onCancel={() => {}} />);
    await fillCreate({ accessKeyId: 'AKIAIOSFODNN7EXAMPLE' }); // secret left blank
    // The native `required` attribute blocks implicit submission in jsdom;
    // dispatch the submit event directly to exercise the form's own validation.
    fireEvent.submit(screen.getByLabelText(/credentials name/i).closest('form')!);

    expect(await screen.findByText('AWS Secret Access Key is required')).toBeTruthy();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('create accepts an ASIA temporary key', async () => {
    const onSubmit = vi.fn();
    render(<CloudCredentialsForm onSubmit={onSubmit} onCancel={() => {}} />);
    await fillCreate({
      accessKeyId: 'ASIAIOSFODNN7EXAMPLE',
      secretAccessKey: 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',
    });
    await userEvent.setup().click(screen.getByRole('button', { name: /add credentials/i }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const payload = onSubmit.mock.calls[0][0];
    expect(payload.credentials.accessKeyId).toBe('ASIAIOSFODNN7EXAMPLE');
  });

  it('create rejects a malformed access key id', async () => {
    const onSubmit = vi.fn();
    render(<CloudCredentialsForm onSubmit={onSubmit} onCancel={() => {}} />);
    await fillCreate({ accessKeyId: 'NOPE123', secretAccessKey: 's3cr3t-value' });
    await userEvent.setup().click(screen.getByRole('button', { name: /add credentials/i }));

    expect(await screen.findByText('Invalid AWS Access Key ID format')).toBeTruthy();
    expect(onSubmit).not.toHaveBeenCalled();
  });
});

describe('ST-6 CloudCredentialsForm \u2014 edit flow omits blank credential fields', () => {
  const awsInitial = { id: 'c1', name: 'prod-aws', provider: 'aws', region: 'us-east-1' };

  it('edit submits without secretAccessKey when the secret field is blank', async () => {
    const onSubmit = vi.fn();
    render(<CloudCredentialsForm onSubmit={onSubmit} onCancel={() => {}} initialData={awsInitial} />);

    // initialData seeds the form asynchronously (useEffect) \u2014 wait for it.
    const secretInput = await screen.findByLabelText(/aws secret access key/i);
    await waitFor(() => expect((secretInput as HTMLInputElement).placeholder).toBe(STORED_PLACEHOLDER));

    await userEvent.setup().clear(screen.getByLabelText(/default region/i));
    await userEvent.setup().type(screen.getByLabelText(/default region/i), 'us-west-2');
    await userEvent.setup().click(screen.getByRole('button', { name: /update credentials/i }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const payload = onSubmit.mock.calls[0][0];
    expect(payload.region).toBe('us-west-2');
    expect(Object.keys(payload.credentials)).not.toContain('secretAccessKey');
    expect(Object.keys(payload.credentials)).not.toContain('accessKeyId');
    expect(screen.queryByText(/required/i)).toBeNull();
  });

  it('edit includes a newly typed secret (rotation)', async () => {
    const onSubmit = vi.fn();
    render(<CloudCredentialsForm onSubmit={onSubmit} onCancel={() => {}} initialData={awsInitial} />);

    await screen.findByLabelText(/aws secret access key/i);
    await userEvent.setup().type(screen.getByLabelText(/aws secret access key/i), 'RotatedSecret/123');
    await userEvent.setup().click(screen.getByRole('button', { name: /update credentials/i }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const payload = onSubmit.mock.calls[0][0];
    expect(payload.credentials.secretAccessKey).toBe('RotatedSecret/123');
  });

  it('edit GCP submits with empty credentials when the JSON textarea is blank', async () => {
    const onSubmit = vi.fn();
    render(
      <CloudCredentialsForm
        onSubmit={onSubmit}
        onCancel={() => {}}
        initialData={{ id: 'c2', name: 'prod-gcp', provider: 'gcp', region: 'us-central1' }}
      />
    );

    const textarea = await screen.findByLabelText(/gcp service account json/i);
    await waitFor(() => expect((textarea as HTMLTextAreaElement).placeholder).toBeDefined());
    await userEvent.setup().click(screen.getByRole('button', { name: /update credentials/i }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const payload = onSubmit.mock.calls[0][0];
    expect(payload.credentials).toEqual({});
    expect(screen.queryByText(/required/i)).toBeNull();
  });

  it('edit Azure submits without clientSecret when blank', async () => {
    const onSubmit = vi.fn();
    render(
      <CloudCredentialsForm
        onSubmit={onSubmit}
        onCancel={() => {}}
        initialData={{ id: 'c3', name: 'prod-az', provider: 'azure', region: 'eastus' }}
      />
    );

    const secretInput = await screen.findByLabelText(/azure client secret/i);
    await waitFor(() => expect((secretInput as HTMLInputElement).placeholder).toBe(STORED_PLACEHOLDER));
    await userEvent.setup().click(screen.getByRole('button', { name: /update credentials/i }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const payload = onSubmit.mock.calls[0][0];
    expect(Object.keys(payload.credentials)).not.toContain('clientSecret');
    expect(screen.queryByText(/required/i)).toBeNull();
  });
});
