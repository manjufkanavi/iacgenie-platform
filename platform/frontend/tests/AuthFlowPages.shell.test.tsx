// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R5 — Forgot / Reset / OTP / VerifyEmail mount inside the AuthLayout split
 * shell in every branch, with the OTP countdown, password-rules checklist and
 * verify-flow contracts untouched (shell swap only).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import type React from 'react';

// vi.hoisted keeps the mock handles available when the hoisted vi.mock
// factory runs against the page modules' imports (plan deviation: plain
// top-level consts hit vitest's TDZ here).
const { requestOtpMock, verifyResetMock } = vi.hoisted(() => ({
  requestOtpMock: vi.fn(),
  verifyResetMock: vi.fn(),
}));

vi.mock('../services/localAuthService', () => ({
  localAuthService: {
    requestPasswordResetOTP: requestOtpMock,
    verifyOtpAndResetPassword: verifyResetMock,
  },
}));

// eslint-disable-next-line import/first
import ForgotPasswordPage from '../pages/ForgotPasswordPage';
// eslint-disable-next-line import/first
import ResetPasswordPage from '../pages/ResetPasswordPage';
// eslint-disable-next-line import/first
import VerifyOtpPage from '../pages/VerifyOtpPage';
// eslint-disable-next-line import/first
import VerifyEmailPage from '../pages/VerifyEmailPage';

// House pattern (SignUpPage.shell.test.tsx): act() drains the resolved promise
// chain so React re-renders before assertions.
const flush = async () => {
  await act(async () => {});
};

const jsonResponse = (body: unknown, ok = true) => ({
  ok,
  status: ok ? 200 : 400,
  json: async () => body,
});

const renderAt = (path: string, element: React.ReactElement) =>
  render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>{element}</Routes>
    </MemoryRouter>,
  );

describe('ForgotPasswordPage inside AuthLayout (UX-R5)', () => {
  beforeEach(() => {
    requestOtpMock.mockReset();
  });

  it('mounts the email step inside the split shell', () => {
    render(<ForgotPasswordPage onNavigate={vi.fn()} />);
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
    expect(screen.getByTestId('forgot-password-page')).toBeInTheDocument();
    expect(screen.getByTestId('forgot-password-email-input')).toBeInTheDocument();
    expect(
      screen.getByRole('heading', { level: 1, name: /reset your password/i }),
    ).toBeInTheDocument();
  });

  it('email -> OTP step transition stays inside the shell with the resend countdown intact', async () => {
    requestOtpMock.mockResolvedValueOnce({ token: 'tok-1' });
    render(<ForgotPasswordPage onNavigate={vi.fn()} />);
    fireEvent.change(screen.getByTestId('forgot-password-email-input'), {
      target: { value: 'ada@example.com' },
    });
    fireEvent.click(screen.getByTestId('forgot-password-submit-button'));
    await flush();

    expect(requestOtpMock).toHaveBeenCalledWith('ada@example.com');
    expect(screen.getByTestId('forgot-password-page')).toBeInTheDocument();
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
    expect(screen.getByTestId('forgot-password-verify-button')).toBeInTheDocument();
    expect(screen.getByTestId('resend-timer-container')).toBeInTheDocument();
  });
});

describe('ResetPasswordPage inside AuthLayout (UX-R5)', () => {
  beforeEach(() => {
    verifyResetMock.mockReset();
    sessionStorage.setItem('password_reset_token', encodeURIComponent('tok-1'));
    sessionStorage.setItem('reset_password_email', 'ada@example.com');
  });

  afterEach(() => {
    sessionStorage.clear();
  });

  it('mounts the reset form inside the split shell with the token banner', () => {
    render(<ResetPasswordPage onNavigate={vi.fn()} />);
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
    expect(screen.getByTestId('reset-password-page')).toBeInTheDocument();
    expect(
      screen.getByText('Valid token found. Please create a new password.'),
    ).toBeInTheDocument();
  });

  it('success branch also renders inside the shell; reset contract untouched', async () => {
    verifyResetMock.mockResolvedValueOnce({ email: 'ada@example.com' });
    render(<ResetPasswordPage onNavigate={vi.fn()} />);
    fireEvent.change(screen.getByLabelText('New Password'), { target: { value: 'Longenough1!' } });
    fireEvent.change(screen.getByLabelText('Confirm Password'), { target: { value: 'Longenough1!' } });
    fireEvent.click(screen.getByRole('button', { name: /reset password/i }));
    await flush();

    expect(verifyResetMock).toHaveBeenCalledWith('tok-1', 'Longenough1!');
    expect(screen.getByTestId('reset-password-success-page')).toBeInTheDocument();
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
    expect(screen.getByText('Password Reset Successful!')).toBeInTheDocument();
  });
});

describe('VerifyOtpPage inside AuthLayout (UX-R5)', () => {
  const renderOtp = () =>
    renderAt(
      '/verify-otp/tok-1?email=ada@example.com&action=email_verification',
      <Route path="/verify-otp/:token" element={<VerifyOtpPage />} />,
    );

  it('mounts the OTP entry inside the shell: six digit inputs, countdown, single h1', () => {
    const { container } = renderOtp();
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
    expect(screen.getByTestId('verify-otp-page')).toBeInTheDocument();
    expect(container.querySelectorAll('input[inputmode="numeric"]')).toHaveLength(6);
    expect(screen.getByText('Resend in 60s')).toBeInTheDocument();
    expect(
      screen.getByRole('heading', { level: 1, name: /enter verification code/i }),
    ).toBeInTheDocument();
  });

  it('digit entry still works and never leaves the shell', () => {
    const { container } = renderOtp();
    const [first] = container.querySelectorAll('input[inputmode="numeric"]');
    fireEvent.change(first, { target: { value: '4' } });
    expect((first as HTMLInputElement).value).toBe('4');
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
  });
});

describe('VerifyEmailPage inside AuthLayout (UX-R5)', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  const renderVerifyEmail = () =>
    renderAt('/verify-email/tok-1', <Route path="/verify-email/:token" element={<VerifyEmailPage />} />);

  it('verifying state renders inside the split shell', () => {
    vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
    renderVerifyEmail();
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
    expect(screen.getByTestId('verify-email-page')).toBeInTheDocument();
    expect(
      screen.getByRole('heading', { level: 1, name: /verifying email/i }),
    ).toBeInTheDocument();
  });

  it('success state renders inside the shell and the redirect fires without crashing', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({})));
    const { container } = renderVerifyEmail();
    await flush();

    expect(screen.getByTestId('verify-email-success-page')).toBeInTheDocument();
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
    expect(screen.getByText('Email Verified!')).toBeInTheDocument();

    await act(async () => {
      vi.advanceTimersByTime(2000);
    });
    // navigate('/signin') landed outside the registered route — tree unmounted cleanly.
    expect(container.innerHTML).not.toContain('verify-email-success-page');
  });

  it('error state renders inside the shell with the backend message', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ message: 'Link expired' }, false)));
    renderVerifyEmail();
    await flush();

    expect(screen.getByTestId('verify-email-error-page')).toBeInTheDocument();
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
    expect(screen.getByText('Verification Failed')).toBeInTheDocument();
    expect(screen.getByText('Link expired')).toBeInTheDocument();
  });
});
