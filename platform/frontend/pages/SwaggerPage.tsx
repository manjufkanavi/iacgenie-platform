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
            <div className="flex items-center justify-between mb-4">
                <div className="flex space-x-2">
                    <Button
                        onClick={() => setViewMode('swagger')}
                        className={`${viewMode === 'swagger' ? 'bg-blue-600 text-white' : 'bg-gray-200 text-gray-700 hover:bg-gray-300'}`}
                    >
                        Interactive API
                    </Button>
                    <Button
                        onClick={() => setViewMode('static')}
                        className={`${viewMode === 'static' ? 'bg-blue-600 text-white' : 'bg-gray-200 text-gray-700 hover:bg-gray-300'}`}
                    >
                        Static Docs
                    </Button>
                </div>
            </div>
            {specState.status === 'loading' && (
                <div className="bg-white rounded-lg shadow-sm border border-gray-200 p-8 text-center text-gray-600">
                    Loading API definition from {OPENAPI_URL}...
                </div>
            )}
            {specState.status === 'error' && (
                <div className="bg-white rounded-lg shadow-sm border border-red-200 p-8 text-center space-y-4">
                    <p className="text-red-600 font-medium">
                        Failed to load the API definition from {OPENAPI_URL}
                    </p>
                    <p className="text-gray-600 text-sm">Reason: {specState.error}</p>
                    <Button onClick={loadSpec} className="bg-blue-600 text-white hover:bg-blue-700">
                        Retry
                    </Button>
                </div>
            )}
            {specState.status === 'ready' && viewMode === 'swagger' && (
                <div className="bg-white rounded-lg shadow-sm border border-gray-200">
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
                <div className="bg-white rounded-lg shadow-sm border border-gray-200">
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
