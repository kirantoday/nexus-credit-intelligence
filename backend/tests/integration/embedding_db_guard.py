"""Fail-closed guard for embedding database tests (Milestone 10D.2, Phase 2A.2A).

These tests write rows (then roll them back) and take locks, so they may run
only against a **disposable** database that was prepared for them. Creating one
needs an ADR-013 exception and owner approval; neither is implied here. See
`docs/proposed/10D-database-approval-plan.md`.

Configuration comes **only** from the process environment. No `.env` file, no
application setting and no general database URL is ever used as a fallback.

    NEXUS_ALLOW_EMBEDDING_DB_TESTS           1
    NEXUS_EMBEDDING_TEST_DATABASE_URL        postgresql+psycopg://USER:PASSWORD@HOST:5432/DB?sslmode=require
    NEXUS_EMBEDDING_TEST_EXPECTED_HOST       HOST
    NEXUS_EMBEDDING_TEST_EXPECTED_DATABASE   DB
    NEXUS_EMBEDDING_TEST_CONFIRM_DISPOSABLE  disposable:HOST/DB
    NEXUS_EMBEDDING_TEST_MARKER              nexus-disposable:<16+ random characters>

The marker must already be stored in the target as its database comment, put
there by whoever provisioned it. It is the one check the local configuration
cannot satisfy by itself; this module never writes it.

Outcomes: not opted in -> skip. Opted in but anything missing, ambiguous,
mismatched or unverifiable -> **failure**, so an unsafe run cannot look green.

Order: configuration (no engine exists yet) -> connect -> identity and schema
checks in a read-only transaction -> a new transaction for the test, always
rolled back, on that same connection.

Limits: the checks trust the database's own answers and cannot show that a
target marked disposable really is. Application database settings that exist
only in a `.env` file are not seen, so the comparison with them is partial.
Messages name settings and objects, never values, URLs or driver text.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401 - populates the ORM metadata the schema check reads
from app.db.base import NEXUS_SCHEMA, Base
from tests import isolation

OPT_IN_ENV = "NEXUS_ALLOW_EMBEDDING_DB_TESTS"
URL_ENV = "NEXUS_EMBEDDING_TEST_DATABASE_URL"
HOST_ENV = "NEXUS_EMBEDDING_TEST_EXPECTED_HOST"
DATABASE_ENV = "NEXUS_EMBEDDING_TEST_EXPECTED_DATABASE"
CONFIRM_ENV = "NEXUS_EMBEDDING_TEST_CONFIRM_DISPOSABLE"
MARKER_ENV = "NEXUS_EMBEDDING_TEST_MARKER"

_DRIVER = "postgresql+psycopg"
_MARKER_RE = re.compile(r"nexus-disposable:[A-Za-z0-9_-]{16,}")
_HOSTNAME_RE = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
_TLS_MODES = ("require", "verify-ca", "verify-full")
# libpq reads these even when the URL names a host, and each can redirect or
# reconfigure the connection.
_REDIRECTING_VARIABLES = ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS")
_POOLER_SUFFIX = ".pooler.supabase.com"
_POOLER_PORT = 6543

# Exactly the revisions whose schema these tests have been reviewed against. A
# later revision (for example a future 0024) is refused until it is reviewed,
# added here, and its required objects are listed below.
SUPPORTED_REVISIONS = frozenset({"0023"})
_EXISTING_TABLES = (
    "issuer",
    "provenance",
    "raw_provider_payload",
    "research_document",
    "document_extraction",
    "document_chunk",
    "audit_event",
)
_EMBEDDING_TABLES = (
    "public_document_approval",
    "document_embedding_job",
    "document_chunk_embedding",
    "embedding_call_log",
)
_JOB_TABLE = "document_embedding_job"
_STATUS_CHECK = "ck_document_embedding_job_status"
_REQUIRED_CHECKS = (
    _STATUS_CHECK,
    "ck_document_embedding_job_held_has_reason",
    "ck_document_embedding_job_delay_only_when_pending",
    "ck_document_embedding_job_provider_wide_only_pending_or_held",
)
_SLOT_INDEX = "ux_document_embedding_job_one_active_per_target"
_REQUIRED_INDEXES = (_SLOT_INDEX, "ix_document_embedding_job_provider_wide")


class GuardSkip(Exception):
    """Database testing was not requested."""


class GuardRefusal(Exception):
    """Database testing was requested and is not demonstrably safe."""


@dataclass(frozen=True)
class TestDatabaseConfig:
    __test__ = False  # not a pytest test class

    host: str
    database: str
    url: URL = field(repr=False)
    marker: str = field(repr=False)


@dataclass(frozen=True)
class GuardNames:
    """The environment variables one database test contract reads."""

    opt_in: str
    url: str
    host: str
    database: str
    confirm: str
    marker: str


EMBEDDING_NAMES = GuardNames(OPT_IN_ENV, URL_ENV, HOST_ENV, DATABASE_ENV, CONFIRM_ENV, MARKER_ENV)


def _normalise_host(host: str) -> str:
    return host.strip().lower().rstrip(".")


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    if not value.strip():
        raise GuardRefusal(f"{name} is not set")
    return value


def _parse(raw: str, name: str) -> URL:
    try:
        url = make_url(raw)
    except Exception:  # noqa: BLE001 - the parser's message can echo the URL
        raise GuardRefusal(f"{name} is not a valid database URL") from None
    return url


def _validated_host(url: URL, url_name: str) -> str:
    host = _normalise_host(url.host or "")
    if not host:
        raise GuardRefusal(f"{url_name} must name a host")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not _HOSTNAME_RE.fullmatch(host):
            raise GuardRefusal(f"{url_name} has an ambiguous or unsupported host") from None
        loopback = host == "localhost" or host.endswith(".localhost")
    else:
        loopback = address.is_loopback or address.is_unspecified
    if loopback:
        raise GuardRefusal("loopback targets are refused (no local PostgreSQL; tunnels hide it)")
    if host.endswith(_POOLER_SUFFIX):
        raise GuardRefusal("a shared pooler host cannot identify a project; use a direct host")
    return host


def _application_targets(env: Mapping[str, str]) -> tuple[set[tuple[str, str]], set[str]]:
    """(host, database) pairs and Supabase project references the application
    is configured with in this process. Read only to *refuse* a match."""
    targets: set[tuple[str, str]] = set()
    projects: set[str] = set()
    for name in ("DATABASE_URL", "DIRECT_DATABASE_URL"):
        if not env.get(name, "").strip():
            continue
        try:
            url = make_url(env[name])
        except Exception:  # noqa: BLE001
            raise GuardRefusal(
                f"{name} is set but cannot be parsed, so it cannot be ruled out"
            ) from None
        targets.add((_normalise_host(url.host or ""), url.database or ""))
        user = url.username or ""
        if _normalise_host(url.host or "").endswith(_POOLER_SUFFIX) and "." in user:
            projects.add(user.rsplit(".", 1)[1].lower())
    api = re.match(r"https://([a-z0-9-]+)\.supabase\.co", env.get("SUPABASE_URL", "").lower())
    if api:
        projects.add(api.group(1))
    return targets, projects


def load_config(env: Mapping[str, str], names: GuardNames = EMBEDDING_NAMES) -> TestDatabaseConfig:
    """Validates configuration only; builds no engine and opens nothing."""
    flag = env.get(names.opt_in, "")
    if flag in ("", "0"):
        raise GuardSkip(f"{names.opt_in}=1 not set; database tests never run implicitly")
    if flag != "1":
        raise GuardRefusal(f"{names.opt_in} must be exactly 1 (or unset to skip)")

    raw_url = _required(env, names.url)
    expected_host = _normalise_host(_required(env, names.host))
    expected_database = _required(env, names.database)
    confirmation = _required(env, names.confirm)
    marker = _required(env, names.marker)
    for name in _REDIRECTING_VARIABLES:
        if env.get(name, "").strip():
            raise GuardRefusal(f"{name} is set; it can redirect or reconfigure the connection")

    url = _parse(raw_url, names.url)
    if url.drivername != _DRIVER:
        raise GuardRefusal(f"{names.url} must use the {_DRIVER} scheme")
    host = _validated_host(url, names.url)
    if url.port is None:
        raise GuardRefusal(f"{names.url} must give an explicit port")
    if url.port == _POOLER_PORT:
        raise GuardRefusal("the transaction pooler port is refused; use a direct connection")
    if not url.username:
        raise GuardRefusal(f"{names.url} must name a user")
    database = url.database or ""
    if not database or "/" in database:
        raise GuardRefusal(f"{names.url} must name one database")
    if set(url.query) - {"sslmode"}:
        raise GuardRefusal(f"{names.url} may carry no connection option except sslmode")
    if url.query.get("sslmode") not in _TLS_MODES:
        raise GuardRefusal(f"{names.url} must set sslmode to require, verify-ca or verify-full")

    if host != expected_host:
        raise GuardRefusal(f"the URL host does not match {names.host}")
    if database != expected_database:
        raise GuardRefusal(f"the URL database does not match {names.database}")
    if confirmation != f"disposable:{host}/{database}":
        raise GuardRefusal(f"{names.confirm} must be exactly disposable:<host>/<database>")
    if not _MARKER_RE.fullmatch(marker):
        raise GuardRefusal(f"{names.marker} must be nexus-disposable:<16+ random characters>")

    targets, projects = _application_targets(env)
    if (host, database) in targets or any(host == f"db.{p}.supabase.co" for p in projects):
        raise GuardRefusal("the target is one the application itself is configured to use")
    return TestDatabaseConfig(host=host, database=database, url=url, marker=marker)


def verify_identity(
    connection: Any, config: TestDatabaseConfig, *, marker_name: str = MARKER_ENV
) -> None:
    """Read-only: the database must report the expected name and carry the
    pre-provisioned marker."""
    try:
        database = connection.execute(text("SELECT current_database()")).scalar_one()
        comment = connection.execute(
            text(
                "SELECT shobj_description(oid, 'pg_database') FROM pg_database "
                "WHERE datname = current_database()"
            )
        ).scalar_one()
    except Exception as exc:  # noqa: BLE001 - only the type is safe to show
        raise GuardRefusal(f"identity could not be verified ({type(exc).__name__})") from None
    if database != config.database:
        raise GuardRefusal("the connected database is not the expected one")
    if comment != config.marker:
        raise GuardRefusal(f"the database does not carry the marker named by {marker_name}")


def _schema_problems(connection: Any, inspector: Any) -> list[str]:
    if NEXUS_SCHEMA not in inspector.get_schema_names():
        return [f"schema {NEXUS_SCHEMA} is missing"]
    tables = set(inspector.get_table_names(schema=NEXUS_SCHEMA))
    wanted = (*_EXISTING_TABLES, *_EMBEDDING_TABLES, "alembic_version")
    missing = [f"table {name} is missing" for name in wanted if name not in tables]
    if missing:
        return missing

    problems: list[str] = []
    versions = (
        connection.execute(text(f"SELECT version_num FROM {NEXUS_SCHEMA}.alembic_version"))
        .scalars()
        .all()
    )
    if len(versions) != 1 or versions[0] not in SUPPORTED_REVISIONS:
        problems.append(f"recorded revision is not exactly one of {sorted(SUPPORTED_REVISIONS)}")
    for name in _EMBEDDING_TABLES:
        found = {c["name"] for c in inspector.get_columns(name, schema=NEXUS_SCHEMA)}
        expected = {c.name for c in Base.metadata.tables[f"{NEXUS_SCHEMA}.{name}"].columns}
        problems.extend(f"column {name}.{c} is missing" for c in sorted(expected - found))

    checks = {
        c["name"]: str(c.get("sqltext", ""))
        for c in inspector.get_check_constraints(_JOB_TABLE, schema=NEXUS_SCHEMA)
    }
    problems.extend(f"constraint {n} is missing" for n in _REQUIRED_CHECKS if n not in checks)
    if _STATUS_CHECK in checks and "'held'" not in checks[_STATUS_CHECK]:
        problems.append(f"constraint {_STATUS_CHECK} does not allow held")
    indexes = {i["name"]: i for i in inspector.get_indexes(_JOB_TABLE, schema=NEXUS_SCHEMA)}
    problems.extend(f"index {n} is missing" for n in _REQUIRED_INDEXES if n not in indexes)
    if _SLOT_INDEX in indexes:
        options = indexes[_SLOT_INDEX].get("dialect_options", {})
        if "'held'" not in str(options.get("postgresql_where", "")):
            problems.append(f"index {_SLOT_INDEX} does not cover held")
    return problems


def verify_schema(connection: Any, *, inspector_factory: Callable[[Any], Any] = inspect) -> None:
    """Read-only: requires a supported recorded revision **and** the objects
    revision 0023 creates. Never applies or repairs anything."""
    try:
        problems = _schema_problems(connection, inspector_factory(connection))
    except Exception as exc:  # noqa: BLE001 - only the type is safe to show
        raise GuardRefusal(f"the schema could not be inspected ({type(exc).__name__})") from None
    if problems:
        raise GuardRefusal(
            "incompatible schema (migration 0023 is required): " + "; ".join(problems)
        )


def open_verified_session(
    env: Mapping[str, str],
    *,
    names: GuardNames = EMBEDDING_NAMES,
    schema_check: Callable[..., None] | None = None,
    engine_factory: Callable[..., Any] = create_engine,
    inspector_factory: Callable[[Any], Any] = inspect,
    session_factory: Callable[..., Any] = Session,
) -> Iterator[Session]:
    config = load_config(env, names)
    check_schema = schema_check or verify_schema
    try:
        engine = engine_factory(
            config.url,
            poolclass=NullPool,
            connect_args={
                "options": f"-c search_path={NEXUS_SCHEMA},public",
                "prepare_threshold": None,
            },
        )
    except Exception as exc:  # noqa: BLE001
        raise GuardRefusal(f"no engine could be built ({type(exc).__name__})") from None
    connection = None
    # The driver may reach this verified target, and no other, while held.
    permission = isolation.permitted_database(config.url)
    permission.__enter__()
    try:
        try:
            connection = engine.connect()
            verification = connection.begin()
            connection.execute(text("SET TRANSACTION READ ONLY"))
        except Exception as exc:  # noqa: BLE001 - driver messages can echo the target
            raise GuardRefusal(f"could not open a read-only check ({type(exc).__name__})") from None
        try:
            verify_identity(connection, config, marker_name=names.marker)
            check_schema(connection, inspector_factory=inspector_factory)
        finally:
            verification.rollback()

        transaction = connection.begin()
        # Commits inside the code under test release savepoints only, so the
        # rollback below still discards everything.
        session = session_factory(
            bind=connection, autoflush=False, join_transaction_mode="create_savepoint"
        )
        try:
            yield session
        finally:
            session.close()
            if transaction.is_active:
                transaction.rollback()
    finally:
        if connection is not None:
            connection.close()
        engine.dispose()
        permission.__exit__(None, None, None)


def open_test_session(env: Mapping[str, str], opener: Callable[..., Iterator[Session]]) -> Any:
    """`opener` unless the disposable CI database was asked for, which has its
    own profile and checks (`tests/ci_database/sessions.py`)."""
    from tests.ci_database import sessions

    if not sessions.requested(env):
        return opener(env)

    def disposable() -> Iterator[Session]:
        try:
            yield from sessions.open_session(env)
        except sessions.REFUSALS as exc:
            raise GuardRefusal(str(exc)) from None

    return disposable()


@pytest.fixture
def embedding_db_session() -> Iterator[Session]:
    generator = open_test_session(isolation.guard_environment(), open_verified_session)
    refusal = skipped = None
    try:
        session = next(generator)
    except GuardSkip as exc:
        skipped = str(exc)
    except GuardRefusal as exc:
        refusal = str(exc)
    if skipped is not None:
        pytest.skip(skipped)
    if refusal is not None:
        pytest.fail(f"embedding database tests refused: {refusal}", pytrace=False)
    try:
        yield session
    finally:
        generator.close()
