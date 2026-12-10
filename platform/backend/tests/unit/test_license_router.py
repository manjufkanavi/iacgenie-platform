# SPDX-License-Identifier: MPL-2.0
"""F9.4 licensing HTTP surface — status, offline activation, read-only guard.

Two halves, because F9.4 ships two behaviours that must not be confused:

(A) THE ROUTER (``routers/license.py``). Status is readable by ANY authenticated
    user - the dashboard renders an expiry banner for everybody - while
    binding-request / activate / deactivate are admin-only, because letting a
    viewer re-point the installation's entitlement is privilege escalation with
    a file upload. Failures answer with a STRUCTURED code (WRONG_INSTANCE,
    BAD_FORMAT, ...) and a missing issuer key is a 503 availability problem, not
    a 400 the operator would chase forever.

(B) THE GUARD (``middleware/license_guard.py``). Warn-only by default: with the
    opt-in absent, EVERYTHING passes through - a community install must never be
    bricked by a licensing subsystem. With ``LICENSE_READ_ONLY_UNTIL_ACTIVATED``
    on and no usable grant, mutating calls are refused 403 LICENSING_REQUIRED
    while auth, license administration, health and docs stay reachable, so an
    admin can always walk in and fix it.

Doubling strategy cloned from ``tests/unit/test_notifications_router.py``: a
MINIMAL FastAPI app carrying only the router under test, with the auth provider
stubbed at the instance seam so no JWT/crypto machinery enters a unit test.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_license_router.py -q
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import middleware.auth_middleware as auth_middleware_mod  # noqa: E402
from middleware.license_guard import EXEMPT_PREFIXES, ReadOnlyUntilActivatedMiddleware  # noqa: E402
from routers.license import router as license_router  # noqa: E402
from services import license_service as lic  # noqa: E402

INSTANCE = "ccccddddeeeeffff0000111122223333"
FOREIGN_INSTANCE = "99998888777766665555444433332222"

ADMIN = {"uid": "usr-admin", "email": "admin@example.com", "role": "admin"}
MEMBER = {"uid": "usr-member", "email": "member@example.com", "role": "member"}

LICENSE_ENV_KEYS = (
    "LICENSE_STATE_DIR",
    "LICENSE_PUBLIC_KEY",
    "LICENSE_PUBLIC_KEY_FILE",
    "LICENSE_READ_ONLY_UNTIL_ACTIVATED",
    "LICENSE_PRODUCT_NAME",
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def keypair() -> tuple:
    return lic.generate_keypair()


@pytest.fixture
def lic_env(tmp_path, monkeypatch, keypair) -> Dict[str, Any]:
    """Isolated licensing state dir + configured issuer + pinned instance id."""
    private_pem, public_pem = keypair
    state = tmp_path / "licensing"
    for key in LICENSE_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LICENSE_STATE_DIR", str(state))
    monkeypatch.setenv("LICENSE_PUBLIC_KEY", public_pem)
    state.mkdir(parents=True, exist_ok=True)
    (state / "instance.id").write_text(INSTANCE + "\n", encoding="utf-8")
    return {"private": private_pem, "public": public_pem, "state": state}


@pytest.fixture
def principal(monkeypatch):
    """Stand in for the JWT provider: whatever the test says the caller is."""
    holder: Dict[str, Optional[Dict[str, Any]]] = {"who": MEMBER}

    async def fake_verify_token(request: Request) -> Dict[str, Any]:
        who = holder["who"]
        if who is None:
            raise HTTPException(status_code=401, detail={"error": "UNAUTHORIZED"})
        return dict(who)

    monkeypatch.setattr(auth_middleware_mod.auth_middleware, "verify_token", fake_verify_token)
    return holder


@pytest.fixture
def client(principal) -> TestClient:
    app = FastAPI()
    app.router.redirect_slashes = False
    app.include_router(license_router)
    return TestClient(app)


def grant(env: Dict[str, Any], *, instance_id: str = INSTANCE, **overrides: Any) -> str:
    now = datetime.now(timezone.utc)
    payload: Dict[str, Any] = {
        "license_id": "lic-router-0001",
        "product": lic.PRODUCT_NAME_DEFAULT,
        "edition": "enterprise",
        "customer": "Acme Corp",
        "instance_id": instance_id,
        "issued_at": (now - timedelta(days=1)).isoformat(),
        "expires_at": (now + timedelta(days=90)).isoformat(),
        "grace_days": lic.DEFAULT_GRACE_DAYS,
        "features": [],
    }
    payload.update(overrides)
    return lic.sign_license_payload(payload, env["private"])


def guarded_client(monkeypatch, paths: List[str], **env_overrides: str) -> TestClient:
    """Minimal app: the guard middleware in front of sentinel routes."""
    for key, value in env_overrides.items():
        monkeypatch.setenv(key, value)
    app = FastAPI()
    app.router.redirect_slashes = False
    app.add_middleware(ReadOnlyUntilActivatedMiddleware)

    async def sentinel() -> Dict[str, bool]:
        return {"passthrough": True}

    for path in paths:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            app.add_api_route(path, sentinel, methods=[method])
        app.add_api_route(path, sentinel, methods=["GET"])
    return TestClient(app)


BUSINESS_PATH = "/api/projects/prj-1/apply"



async def _admin_principal(request: Request) -> Dict[str, Any]:
    """Stub auth provider answering as an administrator."""
    return dict(ADMIN)


# ---------------------------------------------------------------------------
# (A) GET /api/license/status
# ---------------------------------------------------------------------------


class TestStatusEndpoint:
    def test_unlicensed_install_reports_honestly(self, client, lic_env):
        body = client.get("/api/license/status").json()
        assert body["state"] == lic.STATE_NO_LICENSE
        assert body["licensed"] is False
        assert body["instance_id"] == INSTANCE
        assert body["enforcement_mode"] == "warn-only"
        assert body["activations_supported"] is True

    def test_activated_license_is_visible_with_counts(self, client, principal, lic_env):
        principal["who"] = ADMIN
        response = client.post("/api/license/activate", json={"license_text": grant(lic_env)})
        assert response.status_code == 200
        body = client.get("/api/license/status").json()
        assert body["licensed"] is True
        assert body["customer"] == "Acme Corp"
        assert body["edition"] == "enterprise"
        assert body["days_until_expiry"] in range(88, 91)
        assert body["state"] in (lic.STATE_VALID, lic.STATE_EXPIRING_SOON)

    def test_member_may_read_status_the_banner_depends_on(self, client, principal, lic_env):
        principal["who"] = MEMBER
        assert client.get("/api/license/status").status_code == 200

    def test_anonymous_callers_are_turned_away(self, client, principal, lic_env):
        principal["who"] = None
        response = client.get("/api/license/status")
        assert response.status_code == 401

    def test_enforcement_flag_is_surfaced_for_the_ui(self, client, lic_env, monkeypatch):
        monkeypatch.setenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", "true")
        body = client.get("/api/license/status").json()
        assert body["enforcement_mode"] == "enforce"
        assert "READ-ONLY" in (body["warning"] or "")


# ---------------------------------------------------------------------------
# (A) GET /api/license/binding-request
# ---------------------------------------------------------------------------


class TestBindingRequestEndpoint:
    def test_admin_gets_what_a_vendor_needs(self, client, principal, lic_env):
        principal["who"] = ADMIN
        body = client.get("/api/license/binding-request").json()
        assert body["instance_id"] == INSTANCE
        assert body["algorithm"] == "Ed25519"
        assert body["accepts_wildcard_instance"] is True
        assert len(body["issuer_key_fingerprint"]) == 16
        int(body["issuer_key_fingerprint"], 16)  # hex, or the vendor typed nonsense

    def test_non_admin_cannot_read_the_binding(self, client, principal, lic_env):
        principal["who"] = MEMBER
        response = client.get("/api/license/binding-request")
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "ADMIN_REQUIRED"

    def test_anonymous_callers_are_turned_away(self, client, principal, lic_env):
        principal["who"] = None
        assert client.get("/api/license/binding-request").status_code == 401

    def test_missing_issuer_key_still_answers(self, client, principal, lic_env, monkeypatch):
        """Degraded config must not 500 the page an admin needs to fix it."""
        principal["who"] = ADMIN
        monkeypatch.delenv("LICENSE_PUBLIC_KEY")
        body = client.get("/api/license/binding-request").json()
        assert body["instance_id"] == INSTANCE
        assert body["issuer_key_fingerprint"] is None


# ---------------------------------------------------------------------------
# (A) POST /api/license/activate + DELETE /api/license
# ---------------------------------------------------------------------------


class TestActivateEndpoint:
    def test_offline_activation_succeeds_and_persists(self, client, principal, lic_env):
        principal["who"] = ADMIN
        text = grant(lic_env)
        response = client.post("/api/license/activate", json={"license_text": text})
        assert response.status_code == 200
        body = response.json()
        assert body["message"] == "License activated"
        assert body["state"]["licensed"] is True
        assert body["state"]["customer"] == "Acme Corp"
        assert (lic_env["state"] / "license.lic").read_text(encoding="utf-8") == text

    def test_grant_for_another_machine_is_refused(self, client, principal, lic_env):
        principal["who"] = ADMIN
        response = client.post(
            "/api/license/activate",
            json={"license_text": grant(lic_env, instance_id=FOREIGN_INSTANCE)},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["error"] == "WRONG_INSTANCE"
        assert not (lic_env["state"] / "license.lic").exists()

    def test_upload_that_is_not_a_license_is_refused_cleanly(self, client, principal, lic_env):
        principal["who"] = ADMIN
        response = client.post("/api/license/activate", json={"license_text": "here is my invoice"})
        assert response.status_code == 400
        assert response.json()["detail"]["error"] == "BAD_FORMAT"

    def test_unsigned_forgery_is_refused(self, client, principal, lic_env):
        principal["who"] = ADMIN
        envelope = json.loads(grant(lic_env))
        envelope["payload"]["edition"] = "ultimate"  # edited after signing
        response = client.post("/api/license/activate", json={"license_text": json.dumps(envelope)})
        assert response.status_code == 400
        assert response.json()["detail"]["error"] == "BAD_SIGNATURE"

    def test_without_an_issuer_key_activation_is_unavailable(self, client, principal, lic_env, monkeypatch):
        principal["who"] = ADMIN
        monkeypatch.delenv("LICENSE_PUBLIC_KEY")
        response = client.post("/api/license/activate", json={"license_text": grant(lic_env)})
        assert response.status_code == 503
        assert response.json()["detail"]["error"] == "NO_PUBLIC_KEY"

    def test_member_cannot_activate(self, client, principal, lic_env):
        principal["who"] = MEMBER
        response = client.post("/api/license/activate", json={"license_text": grant(lic_env)})
        assert response.status_code == 403
        assert not (lic_env["state"] / "license.lic").exists()

    def test_anonymous_caller_cannot_activate(self, client, principal, lic_env):
        principal["who"] = None
        response = client.post("/api/license/activate", json={"license_text": grant(lic_env)})
        assert response.status_code == 401

    def test_body_is_validated(self, client, principal, lic_env):
        principal["who"] = ADMIN
        assert client.post("/api/license/activate", json={}).status_code == 422


class TestDeactivateEndpoint:
    def test_admin_removes_the_license(self, client, principal, lic_env):
        principal["who"] = ADMIN
        lic.activate_license(grant(lic_env), actor="usr-admin")
        response = client.delete("/api/license")
        assert response.status_code == 200
        assert response.json()["removed"] is True
        assert response.json()["state"]["state"] == lic.STATE_NO_LICENSE
        assert not (lic_env["state"] / "license.lic").exists()

    def test_second_removal_reports_nothing_removed(self, client, principal, lic_env):
        principal["who"] = ADMIN
        assert client.delete("/api/license").json()["removed"] is False

    def test_member_cannot_deactivate(self, client, principal, lic_env):
        principal["who"] = MEMBER
        lic.activate_license(grant(lic_env), actor="usr-admin")
        assert client.delete("/api/license").status_code == 403
        assert (lic_env["state"] / "license.lic").is_file()


# ---------------------------------------------------------------------------
# (B) Guard - warn-only default
# ---------------------------------------------------------------------------


class TestGuardWarnOnlyByDefault:
    def test_business_writes_continue_while_unlicensed(self, lic_env, monkeypatch):
        monkeypatch.delenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", raising=False)
        app_client = guarded_client(monkeypatch, [BUSINESS_PATH])
        response = app_client.post(BUSINESS_PATH)
        assert response.status_code == 200
        assert response.json() == {"passthrough": True}

    @pytest.mark.parametrize("toggle", ["false", "0", "no", "", "banana"])
    def test_odd_values_do_not_arm_the_guard(self, lic_env, monkeypatch, toggle):
        monkeypatch.setenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", toggle)
        app_client = guarded_client(monkeypatch, [BUSINESS_PATH])
        assert app_client.post(BUSINESS_PATH).status_code == 200

    def test_expired_license_still_permits_writes_in_warn_only_mode(self, lic_env, monkeypatch):
        monkeypatch.delenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", raising=False)
        now = datetime.now(timezone.utc)
        lic.activate_license(
            grant(
                lic_env,
                issued_at=(now - timedelta(days=400)).isoformat(),
                expires_at=(now - timedelta(days=60)).isoformat(),
            ),
            actor="usr-admin",
        )
        assert lic.evaluate_now().state == lic.STATE_EXPIRED
        app_client = guarded_client(monkeypatch, [BUSINESS_PATH])
        assert app_client.post(BUSINESS_PATH).status_code == 200


# ---------------------------------------------------------------------------
# (B) Guard - enforced
# ---------------------------------------------------------------------------


class TestGuardEnforced:
    ENFORCE = {"LICENSE_READ_ONLY_UNTIL_ACTIVATED": "true"}

    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
    def test_mutations_are_blocked_without_a_license(self, lic_env, monkeypatch, method):
        app_client = guarded_client(monkeypatch, [BUSINESS_PATH], **self.ENFORCE)
        response = getattr(app_client, method)(BUSINESS_PATH)
        assert response.status_code == 403
        body = response.json()
        assert body["error"] == "LICENSING_REQUIRED"
        assert body["code"] == "LICENSING_REQUIRED"
        assert body["license_state"] == lic.STATE_NO_LICENSE
        assert "/api/license/activate" in body["message"]

    @pytest.mark.parametrize("method", ["get", "head", "options"])
    def test_reads_are_never_blocked(self, lic_env, monkeypatch, method):
        """Safe methods sail past the guard whatever the licensing state.

        Asserted as "not a licensing refusal" rather than 200: the sentinel only
        declares POST-family verbs, so routing may still answer 405 - which
        happens DOWNSTREAM of the middleware and proves nothing about it.
        """
        response = getattr(guarded_client(monkeypatch, [BUSINESS_PATH], **self.ENFORCE), method)(
            BUSINESS_PATH
        )
        assert response.status_code != 403
        assert "LICENSING_REQUIRED" not in response.text

    @pytest.mark.parametrize("prefix", list(EXEMPT_PREFIXES))
    def test_exempt_prefixes_stay_reachable(self, lic_env, monkeypatch, prefix):
        """Every documented exemption must survive - they are the escape hatch."""
        sentinel = f"{prefix.rstrip('/')}/probe"
        app_client = guarded_client(monkeypatch, [sentinel], **self.ENFORCE)
        assert app_client.post(sentinel).status_code == 200, f"{prefix} must stay reachable"

    def test_documented_escape_hatches_are_exempt(self, lic_env, monkeypatch):
        """The four prefixes an operator relies on when locked out."""
        paths = [
            "/api/license/activate",
            "/api/auth/login",
            "/api/health/probe",
            "/docs/probe",
        ]
        app_client = guarded_client(monkeypatch, paths, **self.ENFORCE)
        for path in paths:
            assert app_client.post(path).status_code == 200, path

    def test_unrelated_writes_are_blocked(self, lic_env, monkeypatch):
        app_client = guarded_client(
            monkeypatch,
            ["/api/billing/subscribe", "/api/projects/prj-1/apply"],
            **self.ENFORCE,
        )
        assert app_client.post("/api/billing/subscribe").status_code == 403
        assert app_client.post("/api/projects/prj-1/apply").status_code == 403

    def test_matching_is_a_plain_prefix_and_says_so(self, lic_env, monkeypatch):
        """Documented trade-off: ``/api/license`` also spares look-alikes.

        Deliberately loose - a stricter segment match would risk locking an
        admin out through a subtly different path, which is the worse failure.
        Recorded here so nobody "fixes" it by surprise.
        """
        app_client = guarded_client(monkeypatch, ["/api/license-adjacent"], **self.ENFORCE)
        assert app_client.post("/api/license-adjacent").status_code == 200

    def test_valid_license_lifts_the_block(self, lic_env, monkeypatch):
        lic.activate_license(grant(lic_env), actor="usr-admin")
        app_client = guarded_client(monkeypatch, [BUSINESS_PATH], **self.ENFORCE)
        assert app_client.post(BUSINESS_PATH).status_code == 200

    def test_grace_period_keeps_writes_alive(self, lic_env, monkeypatch):
        now = datetime.now(timezone.utc)
        lic.activate_license(
            grant(
                lic_env,
                issued_at=(now - timedelta(days=10)).isoformat(),
                expires_at=(now - timedelta(days=2)).isoformat(),
            ),
            actor="usr-admin",
        )
        assert lic.evaluate_now().state == lic.STATE_IN_GRACE
        app_client = guarded_client(monkeypatch, [BUSINESS_PATH], **self.ENFORCE)
        assert app_client.post(BUSINESS_PATH).status_code == 200

    def test_expiring_soon_does_not_block(self, lic_env, monkeypatch):
        now = datetime.now(timezone.utc)
        lic.activate_license(
            grant(lic_env, expires_at=(now + timedelta(days=3)).isoformat()),
            actor="usr-admin",
        )
        assert lic.evaluate_now().state == lic.STATE_EXPIRING_SOON
        app_client = guarded_client(monkeypatch, [BUSINESS_PATH], **self.ENFORCE)
        assert app_client.post(BUSINESS_PATH).status_code == 200

    def test_elapsed_grace_blocks_and_names_the_state(self, lic_env, monkeypatch):
        now = datetime.now(timezone.utc)
        lic.activate_license(
            grant(
                lic_env,
                issued_at=(now - timedelta(days=400)).isoformat(),
                expires_at=(now - timedelta(days=60)).isoformat(),
            ),
            actor="usr-admin",
        )
        app_client = guarded_client(monkeypatch, [BUSINESS_PATH], **self.ENFORCE)
        response = app_client.post(BUSINESS_PATH)
        assert response.status_code == 403
        assert response.json()["license_state"] == lic.STATE_EXPIRED
        assert "grace period elapsed" in response.json()["message"]

    def test_activation_still_works_while_the_platform_is_read_only(
        self, lic_env, monkeypatch
    ):
        """The whole safety story collapses if the fix-it endpoint is blocked."""
        monkeypatch.setenv("LICENSE_READ_ONLY_UNTIL_ACTIVATED", "true")
        app = FastAPI()
        app.router.redirect_slashes = False
        app.add_middleware(ReadOnlyUntilActivatedMiddleware)
        app.include_router(license_router)

        async def sentinel() -> Dict[str, bool]:
            return {"passthrough": True}

        app.add_api_route(BUSINESS_PATH, sentinel, methods=["POST"])
        app_client = TestClient(app)

        monkeypatch.setattr(
            auth_middleware_mod.auth_middleware,
            "verify_token",
            _admin_principal,
        )
        probe = app_client.post("/api/projects/prj-1/apply")
        assert probe.status_code == 403  # business write blocked...
        revived = app_client.post("/api/license/activate", json={"license_text": grant(lic_env)})
        assert revived.status_code == 200  # ...but activation goes through
        assert app_client.post("/api/projects/prj-1/apply").status_code == 200


# ---------------------------------------------------------------------------
# Wiring sanity (pattern borrowed from tests/unit/test_drift_api.py)
# ---------------------------------------------------------------------------


def test_app_factory_registers_the_license_router():
    """A forgotten include is an invisible API - and an unactivatable install."""
    source = (BACKEND_ROOT / "app_factory.py").read_text(encoding="utf-8")

    assert "from routers.license import router as license_router" in source
    assert "app.include_router(license_router)" in source


def test_app_factory_mounts_the_guard_only_when_opted_in():
    """Warn-only is the shipped posture: the mount itself must be conditional.

    Checked STATICALLY because ``create_app()`` drags in the whole application
    (broker, telemetry, database pools); the two-line contract is what needs
    guarding, not the lifespan.
    """
    source = (BACKEND_ROOT / "app_factory.py").read_text(encoding="utf-8")

    assert "from middleware.license_guard import ReadOnlyUntilActivatedMiddleware" in source
    assert "app.add_middleware(ReadOnlyUntilActivatedMiddleware)" in source
    # The mount sits behind the enforcement predicate, never unconditional.
    mount_line = next(i for i, line in enumerate(source.splitlines()) if "add_middleware(ReadOnlyUntilActivatedMiddleware)" in line)
    window = "\n".join(source.splitlines()[max(0, mount_line - 6) : mount_line])
    assert "if _licensing_enforced():" in window


def test_router_surface_is_exactly_the_four_documented_operations():
    assert {route.path for route in license_router.routes} == {
        "/api/license/status",
        "/api/license/binding-request",
        "/api/license/activate",
        "/api/license",
    }
    assert license_router.prefix == "/api/license"
    assert license_router.tags == ["License"]
