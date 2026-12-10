# SPDX-License-Identifier: MPL-2.0
"""P5.8 hybrid tenancy: org -> engine routing, secret indirection, fallback.

The properties pinned here, in the order they matter:

1. ROUTING - a ``shared`` row routes shared, a healthy ``dedicated`` row routes
   dedicated, an UNKNOWN org routes shared instead of raising (a fresh install,
   a SQLite dev box and a not-yet-backfilled org all land there), and a
   tenant-less request is answered without inventing a tenant or a cache key.
2. SECRET INDIRECTION - the registry holds a POINTER and the DSN is fetched from
   the secret store. No literal connection string may appear in the migration,
   in the router, in a log line, in ``repr()``, in ``str()`` or in ``as_dict()``.
3. FALLBACK - every unhappy dedicated path (inactive row, missing/blank ref,
   unresolved secret, unreachable engine) lands on the SHARED engine and is
   COUNTED. Quiet degradation would leave an enterprise believing it is isolated.
4. CACHING SAFETY - resolutions are memoised under ORG-PREFIXED keys
   (``utils.cache_keys``), so one tenant can never read another's routing
   decision, and a miss/failure is remembered only briefly.
5. LICENSING - the F9.4 entitlement gates dedicated capacity WARN-ONLY by
   default, matching ``middleware/license_guard.py``; enforcement is opt-in.

Runs with NO database and NO network: the registry read and the secret fetch are
the two seams, both replaced here.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_engine_router.py -q
"""

from __future__ import annotations

import ast
import logging
import re
import sys
from unittest import mock
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from db import engine_router as er  # noqa: E402
from utils.cache_keys import belongs_to_org  # noqa: E402

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
MIGRATION_FILE = MIGRATIONS_DIR / "049_org_engines_registry.py"

ALPHA = "11111111-1111-1111-1111-111111111111"
BETA = "22222222-2222-2222-2222-222222222222"
GAMMA = "33333333-3333-3333-3333-333333333333"

SHARED_DSN = "postgresql://svc:hunter2@shared.internal:5432/iacgenie"
DEDICATED_DSN = "postgresql://acme_svc:s3cr3t-pass@acme-db.internal:5432/iacgenie_acme"

SHARED_ROW = {"engine_kind": "shared", "dsn_ref": None, "status": "active"}
DEDICATED_ROW = {
    "engine_kind": "dedicated",
    "dsn_ref": "openbao:secret/data/org-engines/acme#dsn",
    "status": "active",
}


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_router(monkeypatch, tmp_path):
    """Empty cache, neutral environment, and NO side effects outside the test.

    The licensing seam is neutralised for two reasons: routing must not depend
    on whether a grant happens to be installed, and - more practically -
    ``license_service.get_instance_id()`` CREATES ``var/licensing/instance.id``
    on first use, which would litter the source tree on every test run. Tests
    that care about the grant re-patch ``evaluate_now`` themselves and win.
    """
    er.reset_cache()
    for name in (
        er.ENABLED_ENV,
        er.CACHE_TTL_ENV,
        er.ADDR_ENV,
        er.TOKEN_ENV,
        er.KV_MOUNT_ENV,
        er.LICENSE_FEATURE_ENV,
        er.LICENSE_ENFORCED_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LICENSE_STATE_DIR", str(tmp_path / "licensing"))

    from services import license_service

    entitled = license_service.LicenseState(
        licensed=True, features=[er.DEFAULT_LICENSE_FEATURE], edition="enterprise"
    )
    monkeypatch.setattr(license_service, "evaluate_now", lambda **_: entitled)
    yield
    er.reset_cache()


def _feed_rows(rows: Dict[str, Dict[str, Any]], calls: Optional[list] = None):
    """Patch the registry seam with a fixed table (optionally counting reads)."""

    def _row(org_id: Any) -> Optional[Dict[str, Any]]:
        if calls is not None:
            calls.append(str(org_id))
        row = rows.get(str(org_id))
        return dict(row) if row else None

    return _row


def _counter(counter: Any, **labels: str) -> float:
    return float(counter.labels(**labels)._value.get())


@pytest.fixture
def licensed(monkeypatch):
    """Grant the dedicated entitlement through the F9.4 service seam."""
    from services import license_service

    state = license_service.LicenseState(licensed=True, features=["dedicated-db"], edition="enterprise")
    monkeypatch.setattr(license_service, "evaluate_now", lambda **_: state)
    return state


# ---------------------------------------------------------------------------
# 1. Routing resolution
# ---------------------------------------------------------------------------


def test_shared_row_routes_to_the_shared_engine(monkeypatch):
    monkeypatch.setattr(er, "registry_row", _feed_rows({ALPHA: SHARED_ROW}))

    target = er.resolve(ALPHA)

    assert target.engine_kind == er.ENGINE_SHARED
    assert not target.is_dedicated
    assert target.source == "registry"
    assert target.dsn is None and target.dsn_ref is None


def test_dedicated_row_routes_to_its_own_engine(monkeypatch, licensed):
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)

    target = er.resolve(BETA)

    assert target.is_dedicated
    assert target.source == "registry"
    assert target.dsn == DEDICATED_DSN
    assert target.dsn_ref == DEDICATED_ROW["dsn_ref"]
    assert target.entitled is True


def test_unknown_org_is_shared_and_never_raises(monkeypatch):
    """A fresh install / unmigrated org must degrade, not explode."""
    monkeypatch.setattr(er, "registry_row", _feed_rows({}))

    target = er.resolve(GAMMA)

    assert target.engine_kind == er.ENGINE_SHARED
    assert target.reason == er.FALLBACK_UNKNOWN_ORG
    assert not target.fell_back  # nobody asked for dedicated hardware


def test_tenant_less_request_is_shared_and_uncached(monkeypatch):
    """No org => no cache key at all: an unscoped key is the leak we forbid."""
    calls: list = []
    monkeypatch.setattr(er, "registry_row", _feed_rows({}, calls))

    target = er.resolve(None)

    assert target.engine_kind == er.ENGINE_SHARED
    assert target.org_id is None
    assert er._target_key(None) is None
    assert calls == [], "a tenant-less request must not consult the registry"


def test_router_switch_off_short_circuits_everything(monkeypatch):
    calls: list = []
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}, calls))
    monkeypatch.setenv(er.ENABLED_ENV, "false")

    target = er.resolve(BETA)

    assert target.engine_kind == er.ENGINE_SHARED
    assert target.reason == er.FALLBACK_DISABLED
    assert calls == []


def test_inactive_dedicated_row_falls_back_to_shared(monkeypatch, licensed):
    row = dict(DEDICATED_ROW, status=er.STATUS_PROVISIONING)
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: row}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)

    target = er.resolve(BETA)

    assert not target.is_dedicated
    assert target.reason == er.FALLBACK_NOT_ACTIVE
    assert target.fell_back


def test_retired_row_falls_back_to_shared(monkeypatch, licensed):
    row = dict(DEDICATED_ROW, status=er.STATUS_RETIRED)
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: row}))

    target = er.resolve(BETA)

    assert not target.is_dedicated and target.reason == er.FALLBACK_NOT_ACTIVE


def test_registry_lookup_failure_is_swallowed_as_shared(monkeypatch):
    """Pre-049 database / dead pool: 'cannot prove dedicated' means shared."""

    def _boom(_: Any) -> Dict[str, Any]:
        raise RuntimeError("relation org_engines does not exist")

    monkeypatch.setattr(er, "registry_row", _boom)

    target = er.resolve(ALPHA)

    assert target.engine_kind == er.ENGINE_SHARED


def test_describe_exposes_no_secret_material(monkeypatch, licensed):
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)

    view = er.describe(BETA)

    assert view["engine_kind"] == "dedicated"
    assert view["dsn_ref"] == DEDICATED_ROW["dsn_ref"]
    assert "dsn" not in view
    assert "hunter2" not in str(view) and "s3cr3t-pass" not in str(view)


# ---------------------------------------------------------------------------
# 2. Secret-ref indirection
# ---------------------------------------------------------------------------


#: A connection string WITH credentials - the artefact that must never be
#: committed, logged or stored. Scheme-spelling fragments (the router has to
#: recognise ``postgresql://`` to normalise drivers) are not this.
_CREDENTIALED_DSN = re.compile(
    r"(?:postgres(?:ql)?|mysql|mongodb)(?:\+[a-z]+)?://[^\s\x27]*:[^\s\x27]*@",
    re.IGNORECASE,
)


def _code_string_literals(path: Path) -> list:
    """Every STRING LITERAL in a module, docstrings excluded.

    Prose may illustrate what a DSN looks like; CODE must not contain one.
    Parsing with :mod:`ast` is what keeps that distinction honest.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    docstrings.add(id(body[0].value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    ]


def test_registry_migration_holds_no_credentialed_dsn():
    """The migration must not smuggle a connection string anywhere in CODE."""
    offenders = [lit for lit in _code_string_literals(MIGRATION_FILE) if _CREDENTIALED_DSN.search(lit)]

    assert offenders == [], f"a DSN leaked into the migration: {offenders[:1]}"
    # ...and it actively REJECTS one, which is the structural guarantee.
    source = MIGRATION_FILE.read_text(encoding="utf-8")
    assert "org_engines_dsn_ref_not_a_dsn" in source
    assert "position('://' IN dsn_ref) = 0" in source


def test_router_module_holds_no_credentialed_dsn():
    offenders = [
        lit
        for lit in _code_string_literals(BACKEND_ROOT / "db" / "engine_router.py")
        if _CREDENTIALED_DSN.search(lit)
    ]

    assert offenders == [], f"a DSN leaked into the router: {offenders[:1]}"


@pytest.mark.parametrize(
    "ref,expected",
    [
        ("openbao:secret/data/org-engines/acme#dsn", ("secret/data/org-engines/acme", "dsn")),
        ("vault:secret/data/org-engines/acme#url", ("secret/data/org-engines/acme", "url")),
        ("bao:secret/data/x/y", ("secret/data/x/y", "dsn")),
        ("secret/data/org-engines/acme", ("secret/data/org-engines/acme", "dsn")),
        ("org-engines/acme", ("secret/data/org-engines/acme", "dsn")),
    ],
)
def test_pointer_spellings_normalise_to_a_kv_path(ref, expected):
    assert er.parse_secret_ref(ref) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "postgresql://user:pass@host:5432/db",
        "postgres://user@host/db",
        "postgresql+asyncpg://user:pass@host/db",
        "mysql://user:pass@host/db",
    ],
)
def test_a_pasted_dsn_is_refused_even_before_the_database(bad):
    """Belt #2: even if the CHECK constraint were absent, the router refuses."""
    with pytest.raises(er.SecretRefRejected):
        er.parse_secret_ref(bad)


@pytest.mark.parametrize("blank", ["", None, "   "])
def test_empty_pointer_is_refused(blank):
    with pytest.raises(er.SecretRefRejected):
        er.parse_secret_ref(blank)


def test_dsn_comes_from_the_secret_store_not_the_row(monkeypatch, licensed):
    """The row contributes a POINTER; the value arrives from the KV fetch."""
    seen: list = []
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}))

    def _fake_fetch(reference: str) -> str:
        seen.append(reference)
        return DEDICATED_DSN

    monkeypatch.setattr(er, "resolve_secret_ref", _fake_fetch)

    target = er.resolve(BETA)

    assert seen == [DEDICATED_ROW["dsn_ref"]]
    assert target.dsn == DEDICATED_DSN
    assert target.dsn_ref == DEDICATED_ROW["dsn_ref"]


def test_kv_v2_payload_shape_is_understood(monkeypatch):
    monkeypatch.setattr(
        er,
        "_kv_request",
        lambda path, **kw: {"data": {"data": {"dsn": DEDICATED_DSN}, "created_at": "x"}},
    )

    assert er.resolve_secret_ref("secret/data/org-engines/acme") == DEDICATED_DSN


def test_kv_v1_payload_shape_is_understood(monkeypatch):
    monkeypatch.setattr(er, "_kv_request", lambda path, **kw: {"data": {"dsn": DEDICATED_DSN}})

    assert er.resolve_secret_ref("secret/data/org-engines/acme") == DEDICATED_DSN


def test_missing_field_in_secret_is_a_refusal(monkeypatch):
    monkeypatch.setattr(er, "_kv_request", lambda path, **kw: {"data": {"data": {"other": "x"}}})

    with pytest.raises(er.SecretRefRejected):
        er.resolve_secret_ref("secret/data/org-engines/acme")


def test_no_openbao_configuration_is_a_refusal_not_a_crash(monkeypatch):
    for name in (er.ADDR_ENV, er.TOKEN_ENV, "OPENBAO_ADDR", "VAULT_ADDR", "OPENBAO_TOKEN", "VAULT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(er, "_openbao_addr", lambda: "")

    with pytest.raises(er.SecretRefRejected):
        er.resolve_secret_ref("secret/data/org-engines/acme")


def test_masked_dsn_keeps_host_but_drops_the_password():
    masked = er.mask_dsn(DEDICATED_DSN)

    assert "s3cr3t-pass" not in masked
    assert "acme-db.internal" in masked
    assert masked.startswith("postgresql://")


def test_target_repr_str_and_dict_never_leak_the_credential(monkeypatch, licensed):
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)

    target = er.resolve(BETA)

    for rendering in (repr(target), str(target), str(target.as_dict()), target.masked_dsn()):
        assert "s3cr3t-pass" not in rendering


def test_logging_a_resolution_does_not_print_the_dsn(monkeypatch, licensed, caplog):
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)

    with caplog.at_level(logging.INFO, logger="db.engine_router"):
        er.resolve(BETA)

    joined = "".join(record.getMessage() for record in caplog.records)
    assert "s3cr3t-pass" not in joined
    assert DEDICATED_ROW["dsn_ref"] in joined


# ---------------------------------------------------------------------------
# 3. Fallback behaviour (loud, counted, still functional)
# ---------------------------------------------------------------------------


def test_unresolved_secret_falls_back_and_counts(caplog):
    before = _counter(er.ENGINE_ROUTING_FALLBACK_TOTAL, reason=er.FALLBACK_SECRET_UNRESOLVED)

    def _unavailable(_: str) -> str:
        raise er.SecretRefRejected("secret store unreachable")

    with mock.patch.object(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW})), mock.patch.object(
        er, "resolve_secret_ref", _unavailable
    ), caplog.at_level(logging.WARNING, logger="db.engine_router"):
        target = er.resolve(BETA)

    assert not target.is_dedicated
    assert target.source == "fallback"
    assert target.reason == er.FALLBACK_SECRET_UNRESOLVED
    assert _counter(er.ENGINE_ROUTING_FALLBACK_TOTAL, reason=er.FALLBACK_SECRET_UNRESOLVED) > before
    assert "falls back to the SHARED engine" in caplog.text


def test_dedicated_row_without_a_pointer_falls_back():
    """Half-configured rows cannot exist in Postgres; the router still copes."""
    row = dict(DEDICATED_ROW, dsn_ref=None)
    before = _counter(er.ENGINE_ROUTING_FALLBACK_TOTAL, reason=er.FALLBACK_SECRET_MISSING)

    with mock.patch.object(er, "registry_row", _feed_rows({BETA: row})):
        target = er.resolve(BETA)

    assert target.reason == er.FALLBACK_SECRET_MISSING
    assert _counter(er.ENGINE_ROUTING_FALLBACK_TOTAL, reason=er.FALLBACK_SECRET_MISSING) > before


def test_unreachable_engine_returns_the_shared_pool(monkeypatch, licensed):
    sentinel = object()
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)
    monkeypatch.setattr(er, "_probe_dsn", lambda dsn: False)
    monkeypatch.setattr(er, "shared_engine", lambda async_pref=False: sentinel)

    before = _counter(er.ENGINE_ROUTING_FALLBACK_TOTAL, reason=er.FALLBACK_UNREACHABLE)
    target = er.resolve(BETA)
    engine = er.engine_for(target, async_pref=False)

    assert engine is sentinel, "an unreachable dedicated engine must hand back the shared pool"
    assert _counter(er.ENGINE_ROUTING_FALLBACK_TOTAL, reason=er.FALLBACK_UNREACHABLE) > before


def test_reachable_engine_is_built_once_per_org(monkeypatch, licensed):
    built: list = []
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)
    monkeypatch.setattr(er, "_probe_dsn", lambda dsn: True)

    import sqlalchemy

    def _spy(url, *args, **kwargs):
        built.append(url)
        # A stand-in engine: engine_for only stores and returns it, so a real
        # pool (and a real driver) would add nothing but noise here.
        return object()

    monkeypatch.setattr(sqlalchemy, "create_engine", _spy)

    target = er.resolve(BETA)
    first = er.engine_for(target, async_pref=False)
    second = er.engine_for(target, async_pref=False)

    assert first is second, "a dedicated pool must be reused, not rebuilt per call"
    assert len(built) == 1
    assert built[0].startswith("postgresql://")


def test_probe_verdict_is_cached_so_a_dead_engine_is_not_pounded(monkeypatch, licensed):
    probes: list = []
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)
    monkeypatch.setattr(er, "_probe_dsn", lambda dsn: probes.append(dsn) or False)
    monkeypatch.setattr(er, "shared_engine", lambda async_pref=False: object())

    target = er.resolve(BETA)
    er.engine_for(target)
    er.engine_for(target)
    er.engine_for(target)

    assert len(probes) == 1, "reachability is probed once per verdict TTL, not per call"


# ---------------------------------------------------------------------------
# 4. Caching safety
# ---------------------------------------------------------------------------


def test_second_resolution_is_a_cache_hit(monkeypatch, licensed):
    calls: list = []
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}, calls))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)

    first = er.resolve(BETA)
    hits_before = _counter(er.ENGINE_ROUTING_CACHE_TOTAL, result="hit")
    second = er.resolve(BETA)

    assert calls == [BETA], "the registry is read once, then memoised"
    assert second is first
    assert _counter(er.ENGINE_ROUTING_CACHE_TOTAL, result="hit") > hits_before


def test_cache_keys_are_org_prefixed_and_tenant_specific(monkeypatch, licensed):
    monkeypatch.setattr(er, "registry_row", _feed_rows({ALPHA: SHARED_ROW, BETA: DEDICATED_ROW}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)

    er.resolve(ALPHA)
    er.resolve(BETA)

    alpha_key = er._target_key(ALPHA)
    beta_key = er._target_key(BETA)

    assert alpha_key.startswith(f"org:{ALPHA}:")
    assert beta_key.startswith(f"org:{BETA}:")
    assert belongs_to_org(alpha_key, ALPHA) and not belongs_to_org(alpha_key, BETA)
    assert alpha_key != beta_key


def test_invalidation_forces_a_fresh_lookup(monkeypatch, licensed):
    calls: list = []
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}, calls))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)

    er.resolve(BETA)
    er.invalidate(BETA)
    er.resolve(BETA)

    assert calls == [BETA, BETA]


def test_a_miss_heals_faster_than_a_success(monkeypatch):
    """Registering an org must not wait out the long positive TTL."""
    assert er.miss_ttl() < er.cache_ttl()

    calls: list = []
    monkeypatch.setattr(er, "registry_row", _feed_rows({}, calls))

    er.resolve(GAMMA)
    er.resolve(GAMMA)

    assert len(calls) == 1, "within the miss TTL the negative answer stands"


def test_a_zero_miss_ttl_remembers_nothing(monkeypatch):
    """Escape hatch for operators who want every request to re-read the registry."""
    monkeypatch.setattr(er, "miss_ttl", lambda: 0.0)
    calls: list = []
    monkeypatch.setattr(er, "registry_row", _feed_rows({}, calls))

    er.resolve(GAMMA)
    er.resolve(GAMMA)

    assert len(calls) == 2


# ---------------------------------------------------------------------------
# 5. Licensing (F9.4) - warn-only by default
# ---------------------------------------------------------------------------


def test_unlicensed_install_still_routes_dedicated_but_warns(monkeypatch, caplog):
    """Consistent with license_guard: never brick an install over paperwork."""
    from services import license_service

    monkeypatch.setattr(
        license_service, "evaluate_now", lambda **_: license_service.LicenseState(licensed=False)
    )
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)

    before = float(er.ENGINE_DEDICATED_UNLICENSED_TOTAL._value.get())
    with caplog.at_level(logging.WARNING, logger="db.engine_router"):
        target = er.resolve(BETA)

    assert target.is_dedicated, "warn-only posture: the tenant keeps its own database"
    assert target.entitled is False
    assert float(er.ENGINE_DEDICATED_UNLICENSED_TOTAL._value.get()) > before
    assert "warn-only" in caplog.text


def test_enforcement_mode_turns_the_same_condition_into_a_hard_gate(monkeypatch):
    from services import license_service

    monkeypatch.setattr(
        license_service, "evaluate_now", lambda **_: license_service.LicenseState(licensed=False)
    )
    monkeypatch.setenv(er.LICENSE_ENFORCED_ENV, "true")
    monkeypatch.setattr(er, "registry_row", _feed_rows({BETA: DEDICATED_ROW}))
    monkeypatch.setattr(er, "resolve_secret_ref", lambda ref: DEDICATED_DSN)

    target = er.resolve(BETA)

    assert not target.is_dedicated
    assert target.reason == er.FALLBACK_LICENSE_DENIED


def test_wildcard_feature_grant_counts_as_entitled(monkeypatch):
    from services import license_service

    monkeypatch.setattr(
        license_service, "evaluate_now", lambda **_: license_service.LicenseState(licensed=True, features=["*"])
    )

    entitled, reason = er.dedicated_entitlement()

    assert entitled and reason == "feature-granted"


def test_absent_feature_means_unentitled(monkeypatch):
    from services import license_service

    monkeypatch.setattr(
        license_service,
        "evaluate_now",
        lambda **_: license_service.LicenseState(licensed=True, features=["sso"]),
    )

    entitled, reason = er.dedicated_entitlement()

    assert not entitled and reason == "feature-absent"


def test_unreadable_license_does_not_evict_an_enterprise(monkeypatch):
    """Losing the license file must not relocate a paying tenant mid-flight."""
    import services.license_service as license_service

    def _explode(**_: Any) -> Any:
        raise RuntimeError("licensing state unreadable")

    monkeypatch.setattr(license_service, "evaluate_now", _explode)

    entitled, reason = er.dedicated_entitlement()

    assert entitled and reason == "license-unavailable"


# ---------------------------------------------------------------------------
# 6. Integration seams (hooks exist and delegate, no restructuring)
# ---------------------------------------------------------------------------


def test_middleware_publishes_an_engine_target_alongside_the_org():
    from middleware.org_context import ENGINE_TARGET_ATTRIBUTE, STATE_ATTRIBUTE

    assert ENGINE_TARGET_ATTRIBUTE == "engine_target"
    assert STATE_ATTRIBUTE == "org_id"


@pytest.mark.asyncio
async def test_middleware_hook_survives_a_broken_router(monkeypatch):
    """Routing is an optimisation: it must never turn into a 500."""
    from middleware import org_context

    async def _passthrough(request):
        from starlette.responses import PlainTextResponse

        return PlainTextResponse("ok")

    def _explode(_: Any) -> Any:
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(er, "route_for_request", _explode)
    monkeypatch.setattr(
        "starlette.concurrency.run_in_threadpool",
        lambda func, *args: (_ for _ in ()).throw(RuntimeError("no threadpool")),
    )

    target = await org_context.engine_target_for(ALPHA)

    assert target.engine_kind == er.ENGINE_SHARED
    assert target.reason == "router-error"


@pytest.mark.asyncio
async def test_engine_scope_asks_the_router_then_the_existing_scope(monkeypatch):
    """Thin hook: the router picks the engine, org_scope keeps its contract."""
    from db import tenant_scope

    target = er.EngineTarget(org_id=BETA, engine_kind=er.ENGINE_DEDICATED, dsn_ref="r", dsn="d")
    sentinel_engine = object()
    seen: Dict[str, Any] = {}

    monkeypatch.setattr(er, "resolve", lambda org_id: target)
    monkeypatch.setattr(er, "engine_for", lambda tgt, async_pref=False: sentinel_engine)

    @asynccontextmanager
    async def _fake_scope(org_id, *, engine=None):
        seen["org_id"] = org_id
        seen["engine"] = engine
        yield "conn"

    monkeypatch.setattr(tenant_scope, "org_scope", _fake_scope)

    async with tenant_scope.org_engine_scope(BETA) as conn:
        assert conn == "conn"

    assert seen == {"org_id": BETA, "engine": sentinel_engine}


def test_provider_exposes_an_org_aware_session_factory():
    from db.db_provider import DatabaseProvider

    assert hasattr(DatabaseProvider, "get_session_factory_for_org")


@pytest.mark.asyncio
async def test_provider_hook_delegates_to_the_router(monkeypatch):
    from db.db_provider import DatabaseProvider

    sentinel = object()
    seen: Dict[str, Any] = {}
    monkeypatch.setattr(er, "resolve", lambda org_id: seen.setdefault("org", org_id) or er.EngineTarget(org_id))
    monkeypatch.setattr(er, "session_factory_for", lambda tgt, async_pref=False: sentinel)

    provider = DatabaseProvider()
    factory = await provider.get_session_factory_for_org(ALPHA)

    assert factory is sentinel
    assert seen["org"] == ALPHA


def test_non_postgres_has_no_registry_and_answers_shared(monkeypatch):
    """SQLite dev boxes and the unit suite: no table, no dedicated tier, no error."""
    monkeypatch.setattr(er, "_registry_engine", lambda: None)

    assert er.registry_available() is False
    assert er.registry_row(ALPHA) is None
    assert er.resolve(ALPHA).engine_kind == er.ENGINE_SHARED
