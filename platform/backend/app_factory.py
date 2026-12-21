# SPDX-License-Identifier: MPL-2.0
"""Application factory for the Iacgenie FastAPI application.

Extracts app construction (middleware, routers, lifecycle) from main.py
to break circular imports and enable per-process instantiation.
"""

import logging
from contextlib import asynccontextmanager
from typing import Any

logger = logging.getLogger(__name__)

from dotenv import load_dotenv
from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from slowapi import Limiter
from slowapi.util import get_remote_address

# Import middleware
from middleware.correlation_id import CorrelationIDMiddleware
from middleware.error_handling import error_handling_middleware
from middleware.logging_middleware import logging_middleware
from middleware.rate_limiting import rate_limit_middleware
from middleware.tenant_middleware import tenant_middleware

# Import tracing — initialised in the lifespan startup below. VFY-4.2: a
# module-level init_tracing() ran before logging was configured (swallowing
# the exporter-decision log line) and before load_dotenv() could surface
# OTEL_EXPORTER_OTLP_ENDPOINT from an environment file. get_tracer()
# lazily initialises for any pre-startup caller, so nothing races this.
from utils.tracing import init_tracing

# Load environment variables
load_dotenv()

# Allow specific application domains via environment variable
from config.cors import ALLOWED_ORIGINS

# =====================
# Shared singletons
# =====================

# Rate limiter
limiter = Limiter(key_func=get_remote_address)

# Database provider (singleton imported from db_provider module)
from db.db_provider import db_provider  # noqa: F401  # re-exported for main.py

# AgentExecutor placeholder — real instance created per-Celery-task.
# Kept here so routers/workflow.py can import it without circular deps.
# Routers that need a real instance should create one locally or use Celery.
from modules.agent_executor.main import AgentExecutor  # noqa: F401  # re-exported for main.py

agent_executor: Any = None

# Redis broadcast service — created at startup in main.py with a live RedisClient
global_broadcast: Any = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> Any:
    """Application lifespan: startup and graceful shutdown."""
    # VFY-4.2: initialise tracing once logging and dotenv are live, so the
    # opt-in OTel exporter decision (enabled/disabled + target endpoint) is
    # visible in the startup logs instead of being swallowed pre-config.
    init_tracing()
    # F3.1b: cheapest possible pricing warm-up. Guarantees the bundled catalogue
    # is resident BEFORE the first /api/cost call so an air-gapped boot still
    # answers estimates instead of a wall of UNKNOWNs. Strictly best-effort:
    # prime_pricing_seed() swallows everything, so a pricing hiccup can never
    # abort startup.
    try:
        from routers.cost import prime_pricing_seed

        await prime_pricing_seed()
    except Exception:  # pragma: no cover - defensive, helper already guards
        logger.warning("pricing seed warm-up skipped (non-fatal)", exc_info=True)
    # Startup: broadcast is created in main.py
    logger.info("Iacgenie API starting up")
    yield
    # Shutdown: broadcast session_failed for any active sessions
    logger.info("Iacgenie API shutting down — notifying active sessions")
    try:
        from modules.workflow_engine.session_manager import session_manager

        active_states = {
            "created",
            "clarify",
            "coding",
            "validating",
            "planning",
            "applying",
            "testing",
            "git_push",
            "ci_trigger",
            "ci_monitor",
            "human_review",
        }
        sessions = await session_manager.list_sessions()
        active = [s for s in sessions if s.status in active_states]
        if active:
            logger.info("Notifying %d active session(s) of shutdown", len(active))
            for session in active:
                try:
                    global_broadcast.broadcast_session_failed(
                        session.id, "Server shutting down"
                    )
                except Exception:
                    logger.exception("Failed to notify session %s", session.id)
    except Exception:
        logger.exception("Error during graceful shutdown")


def create_app(lifespan_handler: Any = None) -> FastAPI:
    """Build and configure the FastAPI application.

    This factory function centralises all app construction — middleware,
    routers, and top-level endpoints — so that ``main.py`` can import it
    without redefining anything and Celery workers avoid importing it.
    """

    app = FastAPI(
        title="Iacgenie API",
        lifespan=lifespan_handler,
        description="""
# Iacgenie API

A comprehensive API for generating and managing infrastructure-as-code using AI.

## Features

- **AI-Powered Code Generation**: Generate infrastructure code using various AI models

- **Project Management**: Organize and manage your infrastructure projects

- **Deployment Automation**: Deploy generated infrastructure to cloud providers

- **Webhook Integration**: Real-time notifications and external integrations

- **Team Collaboration**: Manage team members and permissions

- **Audit Logging**: Comprehensive audit trail for all operations

## Authentication

Most endpoints require authentication. Include your JWT token in the Authorization header:

```http

Authorization: Bearer <your-jwt-token>

```

## Rate Limiting

API endpoints are protected by rate limiting to ensure fair usage:

- **CRUD Operations**: 100 requests per hour

- **Code Generation**: 30 requests per hour

- **Admin Operations**: 10 requests per hour

- **Webhook Operations**: 50 requests per hour

## Response Format

All API responses follow a standardized format:

```json

{
  "success": true,
  "message": "Operation completed successfully",
  "data": { ... },
  "timestamp": "2025-07-06T17:00:00.000Z"
}

```

### Error Response

```json

{
  "success": false,
  "error": {
    "message": "Error description",
    "code": "ERROR_CODE",
    "statusCode": 400,
    "details": { ... },
    "timestamp": "2025-07-06T17:00:00.000Z"
  }
}

```

## Webhooks

Iacgenie AI supports comprehensive webhook functionality for real-time notifications:

- **Outgoing Webhooks**: Send notifications to external services

- **Incoming Webhooks**: Receive webhooks from external services

- **Event Types**: 20+ supported event types

- **Security**: HMAC signature verification

- **Retry Logic**: Automatic retry with exponential backoff

For detailed webhook documentation, see the Webhooks section.
        """,
        version="2.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        servers=[
            {"url": "http://localhost:8000", "description": "Development server"},
            {"url": "https://api.iacgenie.ai", "description": "Production server"},
        ],
    )

    app.state.limiter = limiter

    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse
    from middleware.error_handling import error_handler

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request, exc):
        status_code = 422
        if request.url.path.startswith("/api/auth") or "/api/auth/" in request.url.path:
            errors = exc.errors()
            # If any error is a value_error and the input is not empty/None, return 400
            if any(
                err.get("type") == "value_error" and err.get("input") not in ("", None)
                for err in errors
            ):
                status_code = 400
        error_response = error_handler.create_error_response(
            message=str(exc.errors()),
            error_code="VALIDATION_ERROR",
            status_code=status_code,
        )
        return JSONResponse(
            status_code=status_code,
            content=error_response,
        )

    # =========================
    # Middleware registration
    # =========================

    # Correlation ID (registered once)
    app.add_middleware(CorrelationIDMiddleware)

    # CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # GZip compression
    app.add_middleware(GZipMiddleware, minimum_size=1000)

    # F9.4: read-only-until-activated guard (Callman pattern). Mounted ONLY when
    # the operator explicitly opted in via LICENSE_READ_ONLY_UNTIL_ACTIVATED;
    # the default posture is warn-only, so a community install is never bricked
    # by a stray export. Registered after CORS/GZip and ahead of the ASGI-level
    # middlewares below, which therefore still wrap it (their error handling and
    # rate limiting apply to licensing refusals alike). Its own EXEMPT_PREFIXES
    # keep /api/license, /api/auth, health and docs reachable so an admin can
    # always upload a replacement grant. Flipping the flag needs a restart: the
    # mount decision is made once, here, at app construction.
    from services.license_service import enforcement_enabled as _licensing_enforced

    if _licensing_enforced():
        from middleware.license_guard import ReadOnlyUntilActivatedMiddleware

        app.add_middleware(ReadOnlyUntilActivatedMiddleware)

    # F8.2: ORG CONTEXT. Registered FIRST among the HTTP middlewares, which -
    # because Starlette wraps in registration order - puts it INNERMOST, i.e. it
    # runs AFTER auth/tenant resolution and closest to the router. That placement
    # is the requirement, not a stylistic choice: the middleware reads the identity
    # the auth layer settled on and publishes request.state.org_id for every
    # tenant-scoped consumer (RLS pinning, cache keys, object paths, feeds).
    from middleware.org_context import org_context_middleware

    app.middleware("http")(org_context_middleware)

    # HTTP-level middleware (order: logging, tenant, error, rate limit)
    app.middleware("http")(logging_middleware)
    app.middleware("http")(tenant_middleware)
    app.middleware("http")(error_handling_middleware)
    app.middleware("http")(rate_limit_middleware)

    # =========================
    # Router registration
    # =========================

    # Import routers
    from routers.auth import router as auth_router
    from routers.projects import router as projects_router
    from routers.crud import (
        team_members_router,
        integrations_router,
        api_keys_router,
        audit_logs_router,
        generations_router,
        deployments_router,
        billing_router as billing_router,
        model_configs_router,
        git_repositories_router,
        cloud_credentials_router,
    )
    from routers.clouds import router as clouds_router
    from routers.license import router as license_router
    from routers.cost import router as cost_router
    from routers.artifacts import router as artifacts_router
    from routers.webhooks import webhooks_router
    from routers.persistence import router as persistence_router
    from routers.workflow import router as workflow_router
    from routers.llm import router as llm_router
    from routers.secrets import router as secrets_router
    from routers.git import router as git_router
    from routers.agents import router as agents_router
    from routers.sandbox import router as sandbox_router
    from routers.code import router as code_router
    from routers.tofu import router as tofu_router
    # T7: stage-fix AI loop backend. Mounted BEFORE tofu_router below -
    # tofu's /{session_id}/{stage} catch-all would swallow 'stage-fixes'
    # as a stage name if it matched first (card T7, decision D2).
    from routers.stage_fixes import router as stage_fixes_router
    from routers.pipeline import router as pipeline_router
    from routers.ws_pipeline import router as ws_pipeline_router
    from routers.database import router as database_router
    from routers.observability import router as observability_router
    from routers.metrics import router as metrics_router
    from routers.architect import router as architect_router
    from routers.recipe_gallery import router as recipe_gallery_router
    from routers.budget import router as budget_router
    from routers.cm import router as cm_router
    from routers.monitoring import router as monitoring_router
    from routers.monitoring_webhooks import router as monitoring_webhooks_router
    from routers.remediation import router as remediation_router
    from routers.drift import router as drift_router
    from routers.addresses import router as addresses_router
    from routers.notifications import router as notifications_router
    from routers.gates import router as gates_router
    from routers.import_ import router as import_router
    from routers.import_generate import router as import_generate_router
    from routers.import_adopt import router as import_adopt_router
    from routers.repo_adopt import router as repo_adopt_router
    # U1.2 follow-up: provider health probe RELAYED through the backend. The
    # browser cannot dial a host-run inference server (loopback + CORS), so the
    # reachability pill / wizard / generator pre-flight ask US to probe and let
    # utils/gateway_host.py do the Docker host-gateway dance for them.
    from routers.llm_health import router as llm_health_router
    from routers.prompt_suggestions import router as prompt_suggestions_router
    # P3.1 (card T9): suggestion impression telemetry (shown/accepted/dismissed JSONL sink).
    from routers.suggestion_telemetry import router as suggestion_telemetry_router
    # F8.4: CASL-style ability surface - GET /api/abilities/me feeds the
    # dashboard's hide/disable decisions (hooks/useAbilities.ts).
    from routers.abilities import router as abilities_router
    # F8.5: organisations & invitations - the /api/orgs surface (members,
    # invites, per-project role overrides) plus the session-authenticated
    # /api/invitations/{token}/accept redemption route. First consumer of
    # repositories/org_repository.py; authZ rides F8.4 require_ability.
    from routers.orgs import invitations_router, orgs_router
    # F8.7: admin-configurable IdP group -> role mapping (Settings -> SSO).
    # Installation-level configuration living beside the org routers but on its
    # OWN prefix: the realm belongs to the install, not to one organisation.
    from routers.idp_mapping import idp_mapping_router
    # P5.4 / F8.10: SCIM 2.0 provisioning (Okta / Entra joiner-leaver). Lives on
    # its OWN /scim prefix and authenticates with an ORG-SCOPED bearer token,
    # NOT a platform JWT - see routers/scim.py for why that distinction is
    # structural rather than cosmetic. Logic sits in the framework-free
    # platform/backend/scim/ package so an ee/ extractor can lift it wholesale.
    from routers.scim import (
        groups_router as scim_groups_router,
        register_scim_error_handler,
        users_router as scim_users_router,
    )

    app.include_router(auth_router)
    app.include_router(team_members_router)
    app.include_router(integrations_router)
    app.include_router(api_keys_router)
    app.include_router(audit_logs_router)
    app.include_router(generations_router)
    app.include_router(deployments_router)
    app.include_router(billing_router)
    app.include_router(model_configs_router)
    app.include_router(git_repositories_router)
    app.include_router(cloud_credentials_router)
    app.include_router(cost_router)
    app.include_router(clouds_router)
    app.include_router(webhooks_router)
    app.include_router(persistence_router)
    app.include_router(workflow_router)
    app.include_router(artifacts_router)
    app.include_router(llm_router)
    app.include_router(secrets_router)
    app.include_router(git_router)
    app.include_router(agents_router)
    app.include_router(sandbox_router)
    app.include_router(code_router)
    # T7 order is load-bearing: stage_fixes MUST be included before tofu_router,
    # whose /{session_id}/{stage} catch-all would otherwise capture 'stage-fixes'.
    app.include_router(stage_fixes_router)
    app.include_router(tofu_router)
    app.include_router(projects_router)
    app.include_router(pipeline_router)
    app.include_router(ws_pipeline_router)
    app.include_router(database_router)
    app.include_router(observability_router)
    app.include_router(metrics_router)
    # F3.2: curated architecture-recipe catalog (read half; the agent
    # flow that creates sessions/options arrives in F3.3).
    app.include_router(architect_router)
    # P5.6: the recipe GALLERY evolved from that catalog - browse/submit/
    # moderate/rate/version/instantiate over /api/recipes (migration 048).
    app.include_router(recipe_gallery_router)
    # F3.6: budget policy surfaces (project ceilings, decision history and the
    # read-only "would this apply pass?" preview).
    app.include_router(budget_router)
    # F1.2: configuration-management bindings, converge/verify runs, dry-run and
    # inventory aggregation over the pinned runner images (infra/runner-images/).
    app.include_router(cm_router)
    # F7.1: per-project monitoring schedules consumed by the drift sweep beat
    # (services/drift/scheduler.py); the defaults live in migration 020.
    app.include_router(monitoring_router)
    # F7.3: guarded remediation proposals - the drafting half of the loop
    # (services/remediation/, agents/remediation_agent.py); approval and rollback
    # arrive with F7.8/F7.9 and are deliberately absent here.
    app.include_router(remediation_router)
    # F2.5: normalized drift events - the human end of the drift lane (list,
    # inspect, ack/snooze/resolve). Detection stays with services/drift/ and the
    # worker; this router only displays and triages what they recorded.
    app.include_router(drift_router)
    # F2.6: state_addresses correlation layer - tofu address <-> cloud id/ARN
    # <-> CM node. Own /api/addresses prefix on PURPOSE: routers/state.py owns
    # GET /api/state/{session_id}, so nesting this beneath it would be captured
    # by that parameterised route depending on include order.
    app.include_router(addresses_router)
    # F2.8: the notification inbox behind the dashboard bell, plus the per-workspace
    # drift alert channels (bell / SMTP2GO email / signed outbound webhook) that
    # services/drift/notifier.py fans events out to. Reads are scoped to the caller;
    # changing a channel is owner/admin only.
    app.include_router(notifications_router)
    # F7.2: OPTIONAL AWS Config/EventBridge relay - HMAC-signed webhook
    # ingestion plus the operator status/template surfaces. Shares the
    # /api/monitoring prefix with the schedules router above; distinct paths.
    app.include_router(monitoring_webhooks_router)
    # F7.4: deterministic G1 (syntax/format) + G2 (policy vs the SEPARATE
    # iacgenie-policies bundle) gates with explainable denials; stateless so
    # the F7.3 proposal flow, Celery and ad-hoc API calls share one engine.
    app.include_router(gates_router)
    # F6.1 brownfield import: sessions + discovery scanner (EVOLUTION-PLAN F6).
    app.include_router(import_router)
    # F6.3 brownfield generate: the plan -generate-config-out loop's HTTP face
    # (kick-off, artifacts, classified residual report). Second router on the
    # /api/import prefix — distinct paths, so F6.1's surface is untouched.
    app.include_router(import_generate_router)
    # F6.4: brownfield ADOPTION - commit generated code to the project's Gitea
    # migration branch, apply-import into project state, guards default ON.
    app.include_router(import_adopt_router)
    # F6.5: code-adoption path ("bring your repo") - evaluate somebody's existing
    # IaC repo (sandbox init/validate/plan + provider-version mismatch report +
    # import-block offer). Third router on the /api/import prefix, distinct paths
    # (/api/import/adopt-repo*), so F6.1/F6.3/F6.4 surfaces are untouched.
    app.include_router(repo_adopt_router)
    # Read-only, authenticated, no project id: the reachability verdict the
    # dashboard consumes in place of a browser-side fetch of <baseUrl>/models.
    app.include_router(llm_health_router)
    app.include_router(prompt_suggestions_router)
    app.include_router(suggestion_telemetry_router)
    # F9.4: offline licensing - status (any authenticated user, drives the UI
    # expiry banner), binding-request + activate + deactivate (admins only).
    # Entirely local: the grant is verified against LICENSE_PUBLIC_KEY, never
    # fetched from a vendor server (no phone-home).
    app.include_router(license_router)
    # F8.4: abilities - the FE's single source of truth for what THIS user
    # may do in THEIR org/project (role + overrides + can{} map).
    app.include_router(abilities_router)
    # F8.5: org tenancy API - member CRUD with last-owner guards, the
    # 7-day single-use invitation lifecycle (hash-at-rest, SMTP2GO/SendGrid
    # delivery) and per-project role overrides. Two routers on distinct
    # prefixes (/api/orgs, /api/invitations) so the public redemption path
    # never nests under the admin surface.
    app.include_router(orgs_router)
    app.include_router(invitations_router)
    # F8.7: the mapping vocabulary the JWT validator consults as a ROLE
    # SUGGESTION at login (membership/overrides in the app DB still win).
    app.include_router(idp_mapping_router)
    # P5.4 / F8.10: SCIM 2.0 Users + Groups endpoints. The exception handler is
    # registered FIRST so a refusal raised anywhere in the scim stack is rendered
    # in SCIM's own error dialect instead of leaking a FastAPI 500 body.
    register_scim_error_handler(app)
    app.include_router(scim_users_router)
    app.include_router(scim_groups_router)

    # Prometheus metrics endpoint
    @app.get("/api/metrics", tags=["metrics"])
    async def prometheus_metrics():
        """Expose Prometheus metrics"""
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    # Disable automatic redirects for trailing slashes
    app.router.redirect_slashes = False

    return app
