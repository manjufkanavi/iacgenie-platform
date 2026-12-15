// SPDX-License-Identifier: MPL-2.0
/**
 * UX-R4 — AuthLayout split-shell gate.
 *
 * jsdom does not run Tailwind, so the shell is asserted class-based (same
 * posture as BrandMark.test.tsx): the brand panel hides below lg, reuses the
 * marketing copy, adds NO heading levels, and tunes its ambient mesh for dark
 * mode. Source gates keep SignIn/SignUp inside the shell — including all four
 * SignUp branches — and stop the old centered-page markup from creeping back.
 * UX-R5 extends the same source gates to Forgot / Reset / OTP / VerifyEmail.
 */
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { render, screen } from '@testing-library/react';

import AuthLayout from '../components/auth/AuthLayout';

const readSource = (relativePath: string): string =>
  readFileSync(resolve(process.cwd(), relativePath), 'utf8');

const renderShell = () =>
  render(
    <AuthLayout>
      <div data-testid="page-column">Welcome back</div>
    </AuthLayout>,
  );

describe('AuthLayout shell', () => {
  it('renders children inside a main landmark under the layout root', () => {
    renderShell();
    expect(screen.getByTestId('auth-layout')).toBeInTheDocument();
    const column = screen.getByTestId('page-column');
    expect(document.querySelector('main')).toContainElement(column);
  });

  it('hides the brand panel below lg and elevates the surface in dark mode', () => {
    renderShell();
    const panel = document.querySelector('aside');
    expect(panel).toBeInTheDocument();
    expect(panel!.className).toContain('hidden');
    expect(panel!.className).toContain('lg:flex');
    expect(panel!.className).toContain('bg-slate-900');
    expect(panel!.className).toContain('dark:bg-slate-950');
  });

  it('reuses the product headline, three value bullets and the trust line', () => {
    renderShell();
    expect(screen.getByText(/Build Cloud Infrastructure/i)).toBeInTheDocument();
    expect(screen.getByText('Multi-Cloud Support')).toBeInTheDocument();
    expect(screen.getByText('Security & Compliance')).toBeInTheDocument();
    expect(screen.getByText('Audit & Compliance')).toBeInTheDocument();
    expect(screen.getByText(/Role-based access control/i)).toBeInTheDocument();
  });

  it('adds no heading levels — pages keep their single <h1>', () => {
    const { container } = renderShell();
    expect(container.querySelectorAll('h1, h2, h3')).toHaveLength(0);
  });

  it('paints the ambient mesh from brand-token orange + indigo, dark-tuned and decorative', () => {
    renderShell();
    const mesh = screen.getByTestId('auth-brand-mesh');
    expect(mesh).toHaveAttribute('aria-hidden', 'true');
    expect(mesh.className).toContain('pointer-events-none');
    expect(mesh.className).toContain('radial-gradient');
    expect(mesh.className).toContain('var(--color-brand-primary)');
    expect(mesh.className).toContain('#6366f1');
    expect(mesh.className).toContain('opacity-[0.18]');
    expect(mesh.className).toContain('dark:opacity-[0.30]');
  });
});

describe('auth pages render inside the shell (UX-R4)', () => {
  it('SignInPage mounts through AuthLayout once and fades its column in once', () => {
    const source = readSource('pages/SignInPage.tsx');
    expect(source.match(/<AuthLayout>/g)).toHaveLength(1);
    expect(source.match(/<Reveal>/g)).toHaveLength(1);
  });

  it('SignUpPage mounts through AuthLayout in ALL FOUR branches', () => {
    const source = readSource('pages/SignUpPage.tsx');
    expect(source.match(/<AuthLayout>/g)).toHaveLength(4);
    expect(source.match(/<Reveal>/g)).toHaveLength(4);
  });

  it('UX-R5 pages mount through AuthLayout once per rendered branch', () => {
    const branches: Array<[string, number]> = [
      ['pages/ForgotPasswordPage.tsx', 1],
      ['pages/ResetPasswordPage.tsx', 2],
      ['pages/VerifyOtpPage.tsx', 4],
      ['pages/VerifyEmailPage.tsx', 3],
    ];
    for (const [file, count] of branches) {
      const source = readSource(file);
      expect(source.match(/<AuthLayout>/g) ?? [], `${file} AuthLayout count`).toHaveLength(count);
      expect(source.match(/<Reveal>/g) ?? [], `${file} Reveal count`).toHaveLength(count);
    }
  });

  it('the ad-hoc centered/gradient shells are gone from the UX-R5 pages', () => {
    for (const file of [
      'pages/ForgotPasswordPage.tsx',
      'pages/ResetPasswordPage.tsx',
      'pages/VerifyOtpPage.tsx',
      'pages/VerifyEmailPage.tsx',
    ]) {
      const source = readSource(file);
      expect(source, `${file} legacy centered shell`).not.toContain(
        'min-h-screen flex items-center justify-center',
      );
      expect(source, `${file} gradient shell`).not.toContain(
        'bg-gradient-to-br from-slate-50 via-blue-50 to-indigo-100',
      );
    }
  });

  it('the old centered-page shell no longer lives in the auth pages', () => {
    for (const file of ['pages/SignInPage.tsx', 'pages/SignUpPage.tsx']) {
      expect(readSource(file), `${file} must not keep the legacy shell`).not.toContain(
        'min-h-screen flex items-center justify-center bg-slate-50',
      );
    }
  });
});
