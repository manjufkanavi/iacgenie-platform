// SPDX-License-Identifier: MPL-2.0
import React, { useCallback, useEffect, useState } from 'react';
import SwaggerUI from 'swagger-ui-react';
import 'swagger-ui-react/swagger-ui.css';
import Button from '../ui/Button';
import { API_BASE } from '../apiBase';

const OPENAPI_URL = `${API_BASE}/openapi.json`;
const REDOC_URL = `${API_BASE}/redoc`;

type SpecState =
    | { status: 'loading'; spec?: undefined; error?: undefined }
    | { status: 'ready'; spec: Record<string, unknown>; error?: undefined }
    | { status: 'error'; spec?: undefined; error: string };

const SwaggerPage: React.FC = () => {
    const [viewMode, setViewMode] = useState<'swagger' | 'static'>('swagger');
    const [specState, setSpecState] = useState<SpecState>({ status: 'loading' });

    const loadSpec = useCallback(() => {
        let cancelled = false;
        setSpecState({ status: 'loading' });
        fetch(OPENAPI_URL)
            .then((response) => {
                if (!response.ok) {
                    throw new Error(`HTTP ${response.status} ${response.statusText}`);
                }
                return response.json();
            })
            .then((spec) => {
                if (!cancelled) {
                    setSpecState({ status: 'ready', spec: spec as Record<string, unknown> });
                }
            })
            .catch((err: unknown) => {
                if (!cancelled) {
                    const message = err instanceof Error ? err.message : String(err);
                    setSpecState({ status: 'error', error: message });
                }
            });
        return () => {
            cancelled = true;
        };
    }, []);

    useEffect(() => loadSpec(), [loadSpec]);

    return (
        <div className="space-y-6">
            {/* Dark-mode overrides for swagger-ui (no built-in dark theme prop) */}
            <style>{`
                .dark .swagger-dark-wrapper { color-scheme: dark; }
                .dark .swagger-dark-wrapper .swagger-ui { color: #e2e8f0; }
                .dark .swagger-dark-wrapper .swagger-ui .information-container,
                .dark .swagger-dark-wrapper .swagger-ui .scheme-container,
                .dark .swagger-dark-wrapper .swagger-ui .opblock-tag-section,
                .dark .swagger-dark-wrapper .swagger-ui .models,
                .dark .swagger-dark-wrapper .swagger-ui .model-box,
                .dark .swagger-dark-wrapper .swagger-ui .parameters-container,
                .dark .swagger-dark-wrapper .swagger-ui .response-col_description,
                .dark .swagger-dark-wrapper .swagger-ui .loading-container { background: #1e293b !important; }
                .dark .swagger-dark-wrapper .swagger-ui .scheme-container { box-shadow: none; }
                .dark .swagger-dark-wrapper .swagger-ui .opblock .opblock-summary,
                .dark .swagger-dark-wrapper .swagger-ui .opblock .opblock-section-header,
                .dark .swagger-dark-wrapper .swagger-ui .model-section,
                .dark .swagger-dark-wrapper .swagger-ui .parameter__name,
                .dark .swagger-dark-wrapper .swagger-ui table thead tr th,
                .dark .swagger-dark-wrapper .swagger-ui table thead tr td { border-bottom: 1px solid #334155 !important; color: #e2e8f0; }
                .dark .swagger-dark-wrapper .swagger-ui .opblock-body,
                .dark .swagger-dark-wrapper .swagger-ui .opblock-description-wrapper,
                .dark .swagger-dark-wrapper .swagger-ui .btn,
                .dark .swagger-dark-wrapper .swagger-ui select,
                .dark .swagger-dark-wrapper .swagger-ui input[type=text],
                .dark .swagger-dark-wrapper .swagger-ui textarea { background-color: #0f172a !important; color: #e2e8f0; border-color: #334155; }
                .dark .swagger-dark-wrapper .swagger-ui .information-container .info .title,
                .dark .swagger-dark-wrapper .swagger-ui h1, .dark .swagger-dark-wrapper .swagger-ui h2,
                .dark .swagger-dark-wrapper .swagger-ui h3, .dark .swagger-dark-wrapper .swagger-ui h4,
                .dark .swagger-dark-wrapper .swagger-ui h5, .dark .swagger-dark-wrapper .swagger-ui label,
                .dark .swagger-dark-wrapper .swagger-ui .model-title,
                .dark .swagger-dark-wrapper .swagger-ui .property-row .property-name { color: #f1f5f9; }
                .dark .swagger-dark-wrapper .swagger-ui .markup,
                .dark .swagger-dark-wrapper .swagger-ui .parameter__type,
                .dark .swagger-dark-wrapper .swagger-ui .model-comment { color: #94a3b8; }
                .dark .swagger-dark-wrapper .swagger-ui .opblock.opblock-post .opblock-summary-method,
                .dark .swagger-dark-wrapper .swagger-ui .opblock.opblock-get .opblock-summary-method,
                .dark .swagger-dark-wrapper .swagger-ui .model-property { color: #f1f5f9; }
            `}</style>
            <div className="flex items-center justify-between mb-4">
                <div className="flex space-x-2">
                    <Button
                        onClick={() => setViewMode('swagger')}
                        className={`${viewMode === 'swagger' ? 'bg-blue-600 text-white' : 'bg-gray-200 text-gray-700 hover:bg-gray-300 dark:bg-slate-700 dark:text-slate-300 dark:hover:bg-slate-600'}`}
                    >
                        Interactive API
                    </Button>
                    <Button
                        onClick={() => setViewMode('static')}
                        className={`${viewMode === 'static' ? 'bg-blue-600 text-white' : 'bg-gray-200 text-gray-700 hover:bg-gray-300 dark:bg-slate-700 dark:text-slate-300 dark:hover:bg-slate-600'}`}
                    >
                        Static Docs
                    </Button>
                </div>
            </div>
            {specState.status === 'loading' && (
                <div className="bg-white dark:bg-slate-800 rounded-lg shadow-sm border border-gray-200 dark:border-slate-700 p-8 text-center text-gray-600 dark:text-slate-300">
                    Loading API definition from {OPENAPI_URL}...
                </div>
            )}
            {specState.status === 'error' && (
                <div className="bg-white dark:bg-slate-800 rounded-lg shadow-sm border border-red-200 dark:border-red-800 p-8 text-center space-y-4">
                    <p className="text-red-600 dark:text-red-400 font-medium">
                        Failed to load the API definition from {OPENAPI_URL}
                    </p>
                    <p className="text-gray-600 dark:text-slate-300 text-sm">Reason: {specState.error}</p>
                    <Button onClick={loadSpec} className="bg-blue-600 text-white hover:bg-blue-700">
                        Retry
                    </Button>
                </div>
            )}
            {specState.status === 'ready' && viewMode === 'swagger' && (
                <div className="swagger-dark-wrapper bg-white dark:bg-slate-800 rounded-lg shadow-sm border border-gray-200 dark:border-slate-700">
                    <SwaggerUI spec={specState.spec}
                        docExpansion="list"
                        defaultModelsExpandDepth={2}
                        defaultModelExpandDepth={2}
                        displayOperationId={false}
                        displayRequestDuration={true}
                        filter={true}
                        showExtensions={true}
                        showCommonExtensions={true}
                        tryItOutEnabled={true}
                    />
                </div>
            )}
            {specState.status === 'ready' && viewMode === 'static' && (
                <div className="bg-white dark:bg-slate-800 rounded-lg shadow-sm border border-gray-200 dark:border-slate-700">
                    <iframe
                        src={REDOC_URL}
                        title="ReDoc API Documentation"
                        className="w-full h-[80vh] border-0 rounded-b-lg"
                        style={{ minHeight: '600px' }}
                    />
                </div>
            )}
        </div>
    );
};

export default SwaggerPage;
