// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R4 — SignUpPage's state machine still mounts inside AuthLayout in every
 * branch reachable from the form (form -> OTP, form -> link-sent), with the
 * submit contract untouched.
 */
import { describe, expect, it, beforeEach, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';

const signupMock = vi.fn();

vi.mock('../store/useAuthStore', () => ({
  useAuthStore: () => ({ signup: signupMock, isLoading: false }),
}));

// eslint-disable-next-line import/first
import SignUpPage from '../pages/SignUpPage';

// House pattern (SignInPage.rateLimit.test.tsx): act() drains the resolved
// signup promise so React re-renders before assertions.
const flush = async () => {
  await act(async () => {});
};

const fillValidForm = () => {
  fireEvent.change(screen.getByTestId('signup-first-name-input'), { target: { value: 'Ada' } });
  fireEvent.change(screen.getByTestId('signup-last-name-input'), { target: { value: 'Lovelace' } });
  fireEvent.change(screen.getByTestId('signup-email-input'), { target: { value: 'ada@example.com' } });
  fireEvent.change(screen.getByTestId('signup-password-input'), { target: { value: 'longenough1' } });
  fireEvent.change(screen.getByTestId('signup-confirm-password-input'), { target: { value: 'longenough1' } });
};

describe('SignUpPage inside AuthLayout (UX-R4)', () => {
  beforeEach(() => {
    signupMock.mockReset();
  });

  it('mounts the main form inside the split shell', () => {
    render(<SignUpPage onNavigate={vi.fn()} />);
    expect(screen.getByTestId('signup-page')).toBeInTheDocument();
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
    expect(screen.getByTestId('signup-first-name-input')).toBeInTheDocument();
    expect(screen.getByTestId('social-login-container')).toBeInTheDocument();
  });

  it('transitions form -> OTP verification still inside the shell', async () => {
    signupMock.mockResolvedValueOnce({ success: true, otpToken: 'tok-1' });
    render(<SignUpPage onNavigate={vi.fn()} />);
    fillValidForm();
    fireEvent.click(screen.getByTestId('signup-submit-button'));
    await flush();

    expect(signupMock).toHaveBeenCalledWith(
      expect.objectContaining({ email: 'ada@example.com', firstName: 'Ada', lastName: 'Lovelace' }),
    );
    expect(screen.getByTestId('signup-otp-page')).toBeInTheDocument();
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
  });

  it('link-verification state also renders inside the shell', async () => {
    signupMock.mockResolvedValueOnce({ success: true });
    render(<SignUpPage onNavigate={vi.fn()} />);
    fillValidForm();
    fireEvent.click(screen.getByTestId('signup-submit-button'));
    await flush();

    expect(screen.getByTestId('signup-verify-email-sent-page')).toBeInTheDocument();
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
  });
});
