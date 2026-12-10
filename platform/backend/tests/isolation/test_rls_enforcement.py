# SPDX-License-Identifier: MPL-2.0
"""ENGINE-LEVEL PROOF -- PostgreSQL ROW LEVEL SECURITY (F8.2, revisions 042/043).

The sibling modules prove the APPLICATION layer on SQLite. This one proves the
layer BENEATH it: that PostgreSQL itself refuses to serve another tenant's rows,
whatever the application forgets to remember. Three properties -- exactly the ones
``043_rls_policies`` promises in its own docstring:

  1. cross-tenant read              => 0 rows   (``USING``)
  2. missing ``app.current_org_id`` => 0 rows   (``nullif(current_setting(..,true),'')``)
  3. write stamped with ANOTHER org => REFUSED  (``WITH CHECK``)

WHY THESE TESTS SKIP CLEANLY
----------------------------
ROW LEVEL SECURITY is a PostgreSQL feature; the ordinary suite runs on SQLite and
a developer rarely has a database to hand. With no reachable PostgreSQL every test
here SKIPS with a stated reason instead of failing or -- worse -- passing vacuously.
Same stance as ``scripts/shadow_read_verification.py``: skipping is honest, silence
is not. Point the module at a database with either::

    IACGENIE_RLS_TEST_DB_URL=postgresql+psycopg2://user:pass@host:5432/db \\
        python3 -m pytest tests/isolation/test_rls_enforcement.py -v

or with the CI service contract (``POSTGRES_HOST`` / ``POSTGRES_PORT`` /
``POSTGRES_USER`` / ``POSTGRES_PASSWORD`` / ``POSTGRES_DB``), which is what
``.github/workflows/isolation-gate.yml`` exports beside its ``postgres:15-alpine``
service. Tally consequence, both documented in README.md: 3 skipped locally,
those 3 PASSED in the gated run.

Ambient ``POSTGRES_*`` is NOT trusted by itself: ``config.database`` loads
``platform/backend/.env`` into the environment, so believing it unconditionally
would make a routine suite run erect a schema and a ROLE inside the developer's
live database. The ``POSTGRES_*`` route is honoured only under ``CI`` (Actions) or
``IACGENIE_RLS_TESTS=1``; the explicit URL above always works.

Under ``CI`` the database is MANDATORY, so an unreachable or unnavigable one FAILS
instead of skipping: the workflow bought a service container for these three tests,
and a gate that shrugs when it arrives would make the documented tally untrue.

PRIVILEGE-DEROLED ROLE, ON PURPOSE
----------------------------------
A superuser or ``BYPASSRLS`` role sails straight THROUGH the policies, so measuring
with one reports a flattering, worthless result. The harness therefore creates a
throwaway LOGIN role (``NOSUPERUSER NOBYPASSRLS``), grants it DML on a private proof
schema, and performs every read and write as THAT role. The administrative
connection is used only to erect the rig, and to take it down again.

PRIVATE SCHEMA, NOT THE LIVE TABLES
-----------------------------------
The rig is a dedicated schema (``isolated_rls_proof``) whose policy is created from
the CONSTANTS migration 043 ships -- ``POLICY_NAME`` and ``POLICY_PREDICATE`` are
imported from the revision file, so the proof tracks the shipped spelling rather
than a copy that can drift. Building it there keeps the proof independent of
whatever data a developer's database happens to hold, and guarantees teardown can
erase everything it created. Nothing outside the schema is touched.

READS GO THROUGH THE REAL PLUMBING
----------------------------------
Scoped reads/writes are issued via ``db.tenant_scope.org_scope_sync`` -- the same
``SET LOCAL`` helper the repositories and Celery tasks use -- so the tests exercise
production plumbing, not a hand-rolled approximation of it.
"""

from __future__ import annotations

import importlib.util
import os
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DatabaseError, SQLAlchemyError

from db.tenant_scope import org_scope_sync

BACKEND_ROOT = Path(__file__).resolve().parents[2]
RLS_REVISION_FILE = BACKEND_ROOT / "migrations" / "versions" / "043_rls_policies.py"

#: Private rig. Both names are fixed literals -- they are interpolated into DDL, so
#: they must never arrive from an environment variable.
PROOF_SCHEMA = "isolated_rls_proof"
PROOF_TABLE = "tenant_rows"
PROOF_RELATION = f"{PROOF_SCHEMA}.{PROOF_TABLE}"
PROOF_ROLE = "iacgenie_isolation_probe"
PROOF_ROLE_PASSWORD = "***"

#: Two hostile tenants. Real UUIDs because ``org_scope_sync.normalize_org_id``
#: (correctly) refuses anything that is not one.
ORG_ALPHA = "11111111-1111-4111-8111-111111111111"
ORG_BETA = "22222222-2222-4222-8222-222222222222"

ROWS_PER_TENANT = 5
CONNECT_TIMEOUT_S = 3

#: Accepted URL shapes for the proof database (``_connect`` guards on these).
_POSTGRES_PREFIXES = ("postgresql://", "postgresql+")

_NO_TARGET = (
    "RLS proof needs a reachable PostgreSQL: set IACGENIE_RLS_TEST_DB_URL or the "
    "CI service contract (POSTGRES_HOST/PORT/USER/PASSWORD/DB). Row Level Security "
    "cannot be demonstrated on SQLite."
)

_SELECT_ROWS = text(
    f"SELECT id, org_id::text AS org_id, owner, payload FROM {PROOF_RELATION}"
)
_SELECT_OWNERS_ROWS = text(
    f"SELECT id, org_id::text AS org_id, owner, payload FROM {PROOF_RELATION} "
    "WHERE owner = :owner"
)
_INSERT_ROW = text(
    f"INSERT INTO {PROOF_RELATION} (id, org_id, owner, payload) "
    "VALUES (:id, CAST(:org_id AS uuid), :owner, :payload)"
)


class RigUnavailable(Exception):
    """Raised when the proof rig cannot be erected (=> SKIP, never a failure)."""


def _load_rls_revision():
    """Load revision 043 by FILE PATH (its module name starts with a digit)."""
    spec = importlib.util.spec_from_file_location("_isolation_rls_revision", RLS_REVISION_FILE)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise RigUnavailable(f"cannot load {RLS_REVISION_FILE}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _first_env(names: tuple[str, ...]) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return None


_TRUTHY = {"1", "true", "yes", "on"}


def _flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in _TRUTHY


def _ci_mode() -> bool:
    """True inside the gated run (GitHub Actions sets ``CI``)."""
    return _flag("CI")


def _requested_locally() -> bool:
    """A human saying "yes, use the database on this machine"."""
    return _flag("IACGENIE_RLS_TESTS")


def _opted_in() -> bool:
    """Has somebody ASKED for the database-backed proof?

    ``platform/backend/.env`` carries the developer's real ``POSTGRES_*`` trio, and
    ``config.database`` loads it into ``os.environ`` on import. Honouring those
    ambient values unconditionally would mean an ordinary ``pytest tests/isolation``
    silently attaching to whatever database the developer happens to run -- erecting
    a schema and a ROLE in it. So the ``POSTGRES_*`` contract is only believed when
    the run opts in explicitly:

      * ``CI`` truthy -- set by GitHub Actions, where the workflow provisions the
        ``postgres:15-alpine`` service and exports the matching credentials;
      * ``IACGENIE_RLS_TESTS=1`` -- a human saying "yes, use my local database".

    Anyone else gets ``None`` and therefore a clean, instant SKIP.
    """
    return _ci_mode() or _requested_locally()


def _unavailable(reason: str) -> None:
    """SKIP on a developer machine, FAIL inside the gate.

    Outside CI there is no promise of a database, so a skip is the honest answer.
    Inside the gated run the workflow BOUGHT a ``postgres:15-alpine`` service for
    exactly these three tests: if it did not come up, the documented tally
    (29 passed) would be a lie, and a merge gate that shrugs is worse than one that
    stops. Escalation is therefore deliberate, not petulance.
    """
    if _ci_mode():
        pytest.fail(f"RLS proof could not run although the gate mandates a database: {reason}")
    pytest.skip(reason)


def resolve_database_url() -> str | None:
    """Target URL: explicit override always wins, else the opted-in ``POSTGRES_*``.

    Returning ``None`` (rather than guessing a localhost default) is what keeps an
    ordinary laptop run instant and deterministic: no probe, no timeout, one skip.
    """
    explicit = _first_env(("IACGENIE_RLS_TEST_DB_URL",))
    if explicit:
        return explicit

    if not _opted_in():
        return None

    host = _first_env(("POSTGRES_HOST", "POSTGRES_SERVER", "PGHOST"))
    user = _first_env(("POSTGRES_USER", "PGUSER"))
    database = _first_env(("POSTGRES_DB", "POSTGRES_DATABASE", "PGDATABASE"))
    if not (host and user and database):
        return None

    port = _first_env(("POSTGRES_PORT", "PGPORT")) or "5432"
    password = _first_env(("POSTGRES_PASSWORD", "PGPASSWORD")) or ""
    credentials = urllib.parse.quote_plus(user)
    if password:
        credentials = f"{credentials}:{urllib.parse.quote_plus(password)}"
    return f"postgresql://{credentials}@{host}:{port}/{urllib.parse.quote(database)}"


def _driver_variants(url: str) -> list[str]:
    """Same URL under whichever PostgreSQL driver this interpreter has."""
    scheme, separator, remainder = url.partition("://")
    if not separator or not scheme.startswith("postgresql"):
        return [url]
    return [f"{driver}://{remainder}" for driver in ("postgresql+psycopg2", "postgresql")]


def _connect(url: str) -> tuple[Engine | None, str | None]:
    """Build a live engine or return ``(None, reason)`` -- never raises.

    Targets that are not PostgreSQL URLs are refused BEFORE any engine exists:
    ``connect_timeout`` is a PostgreSQL-only ``connect_arg``, so handing it to a
    foreign dialect (a stray ``sqlite:``/``mysql:`` URL, a typo) detonates as a
    ``TypeError`` -- an escape hatch a probe whose contract is "never raises" must
    not have. Wrong database and absent database are the same verdict here: nowhere
    to prove RLS from, hence SKIP (or the mandated CI failure) either way.

    ``ImportError`` is caught alongside the SQLAlchemy/system errors because
    constructing a PostgreSQL engine IMPORTS its driver: on an interpreter without
    psycopg2/psycopg the failure is a ``ModuleNotFoundError`` raised before any
    socket is opened. An absent driver is the same circumstance as an absent server
    -- nowhere to prove RLS from -- so it degrades into the documented SKIP (or the
    mandated CI failure) instead of escaping as an opaque collection ERROR.
    """
    if not url.startswith(_POSTGRES_PREFIXES):
        scheme = url.split(":", 1)[0] or "<empty>"
        return None, f"{scheme!r} is not a PostgreSQL URL"

    last_reason = "no driver attempted"
    for candidate in _driver_variants(url):
        engine: Engine | None = None
        try:
            engine = create_engine(candidate, connect_args={"connect_timeout": CONNECT_TIMEOUT_S})
            with engine.connect() as connection:
                if connection.dialect.name != "postgresql":
                    return None, f"{candidate!r} is not PostgreSQL"
            return engine, None
        except (SQLAlchemyError, OSError, ImportError) as exc:
            last_reason = str(exc).splitlines()[0][:200]
            if engine is not None:
                engine.dispose()
    return None, last_reason


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


class RlsProofRig:
    """A private, RLS-enforced relation plus the demoted role that must obey it."""

    def __init__(self, admin_engine: Engine, probe_engine: Engine, role: str) -> None:
        self.admin_engine = admin_engine
        self.probe_engine = probe_engine
        self.role = role

    # -- erection ---------------------------------------------------------
    @classmethod
    def build(cls, admin_engine: Engine) -> RlsProofRig:
        revision = _load_rls_revision()
        policy_name = revision.POLICY_NAME
        predicate = revision.POLICY_PREDICATE

        ddl = [
            f"DROP SCHEMA IF EXISTS {PROOF_SCHEMA} CASCADE",
            f"CREATE SCHEMA {PROOF_SCHEMA}",
            f"""
            CREATE TABLE {PROOF_RELATION} (
                id      text PRIMARY KEY,
                org_id  uuid NOT NULL,
                owner   text NOT NULL,
                payload text NOT NULL DEFAULT ''
            )
            """,
            f"ALTER TABLE {PROOF_RELATION} ENABLE ROW LEVEL SECURITY",
            # FORCE: without it the table OWNER -- which is whom the tests would
            # otherwise connect as -- bypasses the policy entirely.
            f"ALTER TABLE {PROOF_RELATION} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS {_quoted(policy_name)} ON {PROOF_RELATION}",
            f"""
            CREATE POLICY {_quoted(policy_name)} ON {PROOF_RELATION}
                USING ({predicate})
                WITH CHECK ({predicate})
            """,
        ]
        cls._execute_ddl(admin_engine, ddl, "rig DDL")

        role_sql = [
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{PROOF_ROLE}') THEN
                    ALTER ROLE {_quoted(PROOF_ROLE)} NOSUPERUSER NOBYPASSRLS
                        LOGIN PASSWORD '{PROOF_ROLE_PASSWORD}';
                ELSE
                    CREATE ROLE {_quoted(PROOF_ROLE)} NOSUPERUSER NOBYPASSRLS
                        LOGIN PASSWORD '{PROOF_ROLE_PASSWORD}'
                        NOCREATEDB NOCREATEROLE NOINHERIT;
                END IF;
            END
            $$
            """,
            f"GRANT USAGE ON SCHEMA {PROOF_SCHEMA} TO {_quoted(PROOF_ROLE)}",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {PROOF_SCHEMA} "
            f"TO {_quoted(PROOF_ROLE)}",
        ]
        try:
            cls._execute_ddl(admin_engine, role_sql, "probe-role setup")
        except RigUnavailable as exc:
            raise RigUnavailable(f"cannot provision the demoted probe role: {exc}") from exc

        probe_engine = cls._demoted_engine(admin_engine)
        rig = cls(admin_engine, probe_engine, PROOF_ROLE)
        rig.seed()
        return rig

    @staticmethod
    def _execute_ddl(engine: Engine, statements: list[str], stage: str) -> None:
        try:
            with engine.begin() as connection:
                for statement in statements:
                    connection.execute(text(statement))
        except SQLAlchemyError as exc:
            raise RigUnavailable(f"{stage} refused: {str(exc).splitlines()[0][:200]}") from exc

    @staticmethod
    def _demoted_engine(admin_engine: Engine) -> Engine:
        """Second engine, authenticated as the demoted role."""
        url = make_url(admin_engine.url).set(
            username=PROOF_ROLE, password=PROOF_ROLE_PASSWORD
        )
        return create_engine(url, connect_args={"connect_timeout": CONNECT_TIMEOUT_S})

    # -- teardown ---------------------------------------------------------
    def teardown(self) -> None:
        for statement in (
            f"DROP SCHEMA IF EXISTS {PROOF_SCHEMA} CASCADE",
            f"DROP ROLE IF EXISTS {_quoted(self.role)}",
        ):
            try:
                with self.admin_engine.begin() as connection:
                    connection.execute(text(statement))
            except SQLAlchemyError:  # pragma: no cover - best-effort cleanup
                pass
        self.probe_engine.dispose()

    # -- the operations the tests measure ---------------------------------
    def seed(self) -> None:
        """Five rows per tenant, written THROUGH the policy (org stamped correctly)."""
        for org_id, letter in ((ORG_ALPHA, "a"), (ORG_BETA, "b")):
            for index in range(1, ROWS_PER_TENANT + 1):
                self.write(
                    org_id,
                    {
                        "id": f"{letter}-row-{index}",
                        "org_id": org_id,
                        "owner": f"user-{letter}",
                        "payload": f"https://{letter}.example.internal/{index}",
                    },
                )

    def read(self, org_id: str, owner: str | None = None) -> list[dict[str, Any]]:
        """Rows the ENGINE shows while pinned to ``org_id`` (optional owner filter)."""
        statement = _SELECT_OWNERS_ROWS if owner is not None else _SELECT_ROWS
        parameters: dict[str, Any] = {"owner": owner} if owner is not None else {}
        with org_scope_sync(org_id, engine=self.probe_engine) as connection:
            rows = connection.execute(statement, parameters).mappings().all()
        return [dict(row) for row in rows]

    def write(self, org_id: str, row: dict[str, Any]) -> None:
        """One insert inside the tenant's scope; committed by ``org_scope_sync``."""
        with org_scope_sync(org_id, engine=self.probe_engine) as connection:
            connection.execute(_INSERT_ROW, row)

    def unscoped_rows(self) -> list[dict[str, Any]]:
        """Rows seen by a connection that pinned NO tenant at all."""
        with self.probe_engine.connect() as connection:
            rows = connection.execute(_SELECT_ROWS).mappings().all()
        return [dict(row) for row in rows]

    def total_visible_across_tenants(self) -> int:
        """Union of what each tenant may see -- proves the rows PHYSICALLY exist."""
        seen = {row["id"] for row in self.read(ORG_ALPHA)}
        seen |= {row["id"] for row in self.read(ORG_BETA)}
        return len(seen)


@pytest.fixture(scope="module")
def admin_engine():
    """Administrator connection used ONLY to erect and dismantle the rig."""
    url = resolve_database_url()
    if url is None:
        _unavailable(_NO_TARGET)

    engine, reason = _connect(url)
    if engine is None:
        _unavailable(f"{_NO_TARGET} Last attempt failed: {reason}")

    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def rls_proof(admin_engine):
    """The erected rig, or a clean SKIP when it cannot be built."""
    try:
        rig = RlsProofRig.build(admin_engine)
    except RigUnavailable as exc:
        _unavailable(f"RLS proof rig unavailable: {exc}")
    except ImportError as exc:  # pragma: no cover - alembic/sqlalchemy missing
        _unavailable(f"RLS proof rig unavailable: {exc}")

    try:
        yield rig
    finally:
        rig.teardown()


# ---------------------------------------------------------------------------
# 1 -- cross-tenant read => 0 rows
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_rls_cross_tenant_read_returns_zero_rows(rls_proof):
    """Property 1: pinned to ALPHA, the engine will not show BETA's rows."""
    alpha_rows = rls_proof.read(ORG_ALPHA)
    beta_rows = rls_proof.read(ORG_BETA)

    # Positive control first: each tenant really does see its own five rows...
    assert len(alpha_rows) == ROWS_PER_TENANT
    assert len(beta_rows) == ROWS_PER_TENANT
    assert {row["org_id"] for row in alpha_rows} == {ORG_ALPHA}
    assert {row["org_id"] for row in beta_rows} == {ORG_BETA}
    # ...and the UNION of both scopes accounts for every seeded row, so the data is
    # physically present. A zero-row answer downstream is therefore NARROWING, not
    # an empty table (the distinction the whole gate hinges on).
    assert rls_proof.total_visible_across_tenants() == 2 * ROWS_PER_TENANT

    # The cross-tenant probe: ALPHA asks for BETA's rows and gets nothing.
    cross = rls_proof.read(ORG_ALPHA, owner="user-b")
    assert cross == [], f"RLS served another tenant's rows to ALPHA: {cross}"

    # Symmetry: BETA asking for ALPHA's rows likewise gets nothing.
    symmetric = rls_proof.read(ORG_BETA, owner="user-a")
    assert symmetric == [], f"RLS served another tenant's rows to BETA: {symmetric}"


# ---------------------------------------------------------------------------
# 2 -- missing tenant context => 0 rows
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_rls_missing_org_context_returns_zero_rows(rls_proof):
    """Property 2: no ``app.current_org_id`` => ZERO ROWS, not an error, not everything."""
    # Cold connection: the GUC was never set, so the policy compares against NULL.
    assert rls_proof.unscoped_rows() == []

    # POOLED HYGIENE: warm the pool with a scoped transaction, then read again on a
    # recycled connection. ``SET LOCAL`` dies with its transaction, so the second
    # read must STILL see nothing -- the pooled-connection tenant bleed that a plain
    # ``SET`` would introduce.
    assert len(rls_proof.read(ORG_ALPHA)) == ROWS_PER_TENANT
    assert rls_proof.unscoped_rows() == []


# ---------------------------------------------------------------------------
# 3 -- write stamped with another org => refused
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_rls_write_stamped_with_another_org_is_refused(rls_proof):
    """Property 3: ``WITH CHECK`` refuses a row claiming somebody else's org."""
    forged = {
        "id": "forged-cross-org",
        "org_id": ORG_BETA,  # <- not the org this transaction is pinned to
        "owner": "attacker",
        "payload": "https://beta.example.internal/stolen",
    }

    # PostgreSQL answers with SQLSTATE 42501 (insufficient_privilege); SQLAlchemy
    # surfaces it as a DatabaseError subclass. WHAT matters is the refusal AND the
    # absence of the row, both asserted below.
    with pytest.raises(DatabaseError):
        rls_proof.write(ORG_ALPHA, forged)

    # Contrast: the very same role writing ITS OWN org succeeds -- the refusal is
    # the policy discriminating, not a blanket denial of writes.
    rls_proof.write(
        ORG_ALPHA,
        {
            "id": "legitimate-alpha-write",
            "org_id": ORG_ALPHA,
            "owner": "user-a",
            "payload": "https://alpha.example.internal/ok",
        },
    )

    alpha_rows = rls_proof.read(ORG_ALPHA)
    beta_rows = rls_proof.read(ORG_BETA)

    assert all(row["id"] != "forged-cross-org" for row in alpha_rows + beta_rows)
    assert len(alpha_rows) == ROWS_PER_TENANT + 1
    assert len(beta_rows) == ROWS_PER_TENANT
    assert {row["org_id"] for row in beta_rows} == {ORG_BETA}
