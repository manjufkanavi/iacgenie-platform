// SPDX-License-Identifier: MPL-2.0
import React, { useState, useEffect } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import Card from '../ui/Card';
import AuthLayout from '../components/auth/AuthLayout';
import Reveal from '../components/Reveal';

const VerifyEmailPage: React.FC = () => {
  const { token } = useParams<{ token: string }>();
  const navigate = useNavigate();
  const [status, setStatus] = useState<'verifying' | 'success' | 'error'>('verifying');
  const [message, setMessage] = useState('');

  useEffect(() => {
    if (!token) {
      setStatus('error');
      setMessage('Invalid verification link');
      return;
    }

    const verifyEmail = async () => {
      try {
        const response = await fetch(`/api/auth/verify-email/${token}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' }
        });

        const data = await response.json();

        if (response.ok) {
          setStatus('success');
          setMessage('Email verified successfully! Redirecting to sign in...');
          
          setTimeout(() => {
            navigate('/signin');
          }, 2000);
        } else {
          setStatus('error');
          setMessage(data.message || 'Verification failed');
        }
      } catch (error) {
        setStatus('error');
        setMessage('Network error. Please try again.');
      }
    };

    verifyEmail();
  }, [token, navigate]);

  if (status === 'verifying') {
    return (
      <AuthLayout>
        <div className="max-w-md w-full" data-testid="verify-email-page">
          <Reveal>
            <Card className="text-center p-8">
              <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-brand-primary mx-auto mb-4"></div>
              <h1 className="text-xl font-semibold text-slate-900 dark:text-slate-50">Verifying Email</h1>
              <p className="text-slate-600 dark:text-slate-400 mt-2">Please wait while we verify your email address.</p>
            </Card>
          </Reveal>
        </div>
      </AuthLayout>
    );
  }

  if (status === 'success') {
    return (
      <AuthLayout>
        <div className="max-w-md w-full" data-testid="verify-email-success-page">
          <Reveal>
            <Card className="text-center p-8">
              <div className="w-16 h-16 bg-green-100 dark:bg-green-900/30 rounded-full flex items-center justify-center text-green-500 dark:text-green-400 mx-auto mb-4">
                <svg className="w-8 h-8" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
                </svg>
              </div>
              <h1 className="text-2xl font-bold text-slate-900 dark:text-slate-50">Email Verified!</h1>
              <p className="text-green-600 dark:text-green-400 mt-2">{message}</p>
            </Card>
          </Reveal>
        </div>
      </AuthLayout>
    );
  }

  return (
    <AuthLayout>
      <div className="max-w-md w-full" data-testid="verify-email-error-page">
        <Reveal>
          <Card className="text-center p-8">
            <div className="w-16 h-16 bg-red-100 dark:bg-red-900/30 rounded-full flex items-center justify-center text-red-500 dark:text-red-400 mx-auto mb-4">
              <svg className="w-8 h-8" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
              </svg>
            </div>
            <h1 className="text-2xl font-bold text-slate-900 dark:text-slate-50">Verification Failed</h1>
            <p className="text-red-600 dark:text-red-400 mt-2">{message}</p>
            <button
              onClick={() => navigate('/signup')}
              className="mt-4 bg-brand-primary text-white px-6 py-2 rounded-lg hover:bg-brand-primary/90 transition"
            >
              Try Again
            </button>
          </Card>
        </Reveal>
      </div>
    </AuthLayout>
  );
};

export default VerifyEmailPage;