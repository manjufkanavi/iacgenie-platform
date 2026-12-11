// SPDX-License-Identifier: MPL-2.0
/**
 * U0.2 / P0-5 - SignInPage rate-limit UX.
 *
 * A RateLimitError from the store must render an mm:ss countdown banner
 * (`signin-rate-limit-banner`) that ticks down and disappears at zero, while
 * ordinary errors keep the existing red-box rendering with NO banner. A
 * re-submit resets the countdown.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { RateLimitError } from '../services/localAuthService';

const loginMock = vi.fn();

vi.mock('../store/useAuthStore', () => ({
  useAuthStore: () => ({ login: loginMock, isLoading: false }),
}));

vi.mock('../services/keycloakAuthService', () => ({
  handleKeycloakCallback: vi.fn(),
}));

// eslint-disable-next-line import/first
import SignInPage from '../pages/SignInPage';

const fillAndSubmit = () => {
  fireEvent.change(screen.getByTestId('signin-email-input'), {
    target: { value: 'a@x.com' },
  });
  fireEvent.change(screen.getByTestId('signin-password-input'), {
    target: { value: 'pw' },
  });
  fireEvent.click(screen.getByTestId('signin-submit-button'));
};

// Under fake timers RTL's waitFor cannot poll, so flush the promise chain
// deterministically instead: act() drains the pending microtasks of the
// rejected/resolved login and React re-renders before returning.
const flush = async () => {
  await act(async () => {});
};

describe('SignInPage rate-limit countdown (U0.2)', () => {
  beforeEach(() => {
    loginMock.mockReset();
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('renders an mm:ss countdown that ticks and clears at zero', async () => {
    loginMock.mockRejectedValueOnce(
      new RateLimitError('Too many attempts \u2014 try again in 120s', 120),
    );
    render(<SignInPage onSignIn={vi.fn()} onNavigate={vi.fn()} />);
    fillAndSubmit();
    await flush();

    expect(screen.getByTestId('signin-rate-limit-countdown')).toHaveTextContent(
      'Too many attempts \u2014 try again in 02:00',
    );

    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(screen.getByTestId('signin-rate-limit-countdown')).toHaveTextContent('01:00');

    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(screen.queryByTestId('signin-rate-limit-banner')).toBeNull();
  });

  it('leaves generic errors in the plain red box with no banner', async () => {
    loginMock.mockRejectedValueOnce(new Error('Invalid credentials'));
    render(<SignInPage onSignIn={vi.fn()} onNavigate={vi.fn()} />);
    fillAndSubmit();
    await flush();

    expect(screen.getByText('Invalid credentials')).toBeInTheDocument();
    expect(screen.queryByTestId('signin-rate-limit-banner')).toBeNull();
  });

  it('clears the countdown on re-submit with a resolving login', async () => {
    loginMock.mockRejectedValueOnce(
      new RateLimitError('Too many attempts \u2014 try again in 120s', 120),
    );
    const onSignIn = vi.fn();
    render(<SignInPage onSignIn={onSignIn} onNavigate={vi.fn()} />);
    fillAndSubmit();
    await flush();
    expect(screen.getByTestId('signin-rate-limit-banner')).toBeInTheDocument();

    const user = { email: 'a@x.com', name: 'A' };
    loginMock.mockResolvedValueOnce(user);
    fireEvent.change(screen.getByTestId('signin-email-input'), {
      target: { value: 'b@x.com' },
    });
    fireEvent.click(screen.getByTestId('signin-submit-button'));

    await flush();
    expect(onSignIn).toHaveBeenCalledWith(user);
    expect(screen.queryByTestId('signin-rate-limit-banner')).toBeNull();
    expect(screen.queryByTestId('signin-rate-limit-countdown')).toBeNull();
  });
});
