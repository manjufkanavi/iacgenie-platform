// SPDX-License-Identifier: MPL-2.0
/**
 * The numeric knobs are free-text inputs with local string buffers: clearing a
 * box must NOT push 0 upstream, junk must not reach the parent, blur sanitises.
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';

import { AdvancedConfigAccordion } from '../model-config/AdvancedConfigAccordion';
import { AdvancedConfig } from '../constants/models';

const VALUES: AdvancedConfig = {
  max_tokens: 8192, temperature: 0.2, timeout: 300,
  retry_attempts: 3, retry_delay: 2, headers: {}, metadata: {},
};

const mount = () => {
  const onChange = vi.fn<(value: AdvancedConfig) => void>();
  // Callers (ModelConfigPanel) echo the acknowledgement back as `values`.
  const Harness = () => {
    const [values, setValues] = useState<AdvancedConfig>(VALUES);
    return (
      <AdvancedConfigAccordion
        values={values}
        defaults={{}}
        onChange={(next) => {
          onChange(next);
          setValues(next);
        }}
      />
    );
  };
  render(<Harness />);
  fireEvent.click(screen.getByRole('button', { name: /advanced settings/i }));
  return onChange;
};

const lastCommit = (calls: Array<[AdvancedConfig]>): Partial<AdvancedConfig> =>
  (calls[calls.length - 1] || [undefined])[0] || {};

describe('AdvancedConfigAccordion numeric typing', () => {
  it('commits typed integers and leaves the stored value alone on junk', () => {
    const onChange = mount();
    const retries = screen.getByLabelText('Retry Attempts');
    expect(retries.getAttribute('type')).toBe('text');

    fireEvent.change(retries, { target: { value: '7' } });
    expect(lastCommit(onChange.mock.calls).retry_attempts).toBe(7);
    expect(retries).toHaveValue('7');
    const settled = onChange.mock.calls.length;

    fireEvent.change(retries, { target: { value: '' } });
    expect(onChange.mock.calls.length).toBe(settled);
    fireEvent.blur(retries);
    expect(retries).toHaveValue('7');

    fireEvent.change(retries, { target: { value: 'abc' } });
    expect(onChange.mock.calls.length).toBe(settled);
    fireEvent.blur(retries);
    expect(retries).toHaveValue('7');
    expect(onChange.mock.calls.length).toBe(settled);
  });

  it('accepts decimals and clamps temperature to 0..2 on blur', () => {
    const onChange = mount();
    const temp = screen.getByLabelText('Temperature');
    expect(temp.getAttribute('inputmode')).toBe('decimal');

    fireEvent.change(temp, { target: { value: '0.5' } });
    expect(lastCommit(onChange.mock.calls).temperature).toBe(0.5);

    fireEvent.change(temp, { target: { value: '9' } });
    fireEvent.blur(temp);
    expect(lastCommit(onChange.mock.calls).temperature).toBe(2);
    expect(temp).toHaveValue('2');
  });
});
