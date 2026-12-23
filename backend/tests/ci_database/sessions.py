"""The test session for the disposable CI database, as the restricted role.

Used only when `NEXUS_ALLOW_EPHEMERAL_CI_DB` is set. The ordinary contracts are
not involved and not relaxed: they still refuse loopback and require TLS. Every
connection is checked against what this run created before any test can use it,
and each test's work is rolled back.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from tests import isolation
from tests.ci_database import verify
from tests.ci_database.profile import OPT_IN_ENV, CiProfile, CiProfileRefusal, load_profile

SUITE_REVISION = "0023"
_OPTIONS = "-c search_path=nexus,public -c statement_timeout=60000 -c lock_timeout=10000"


def requested(env: Mapping[str, str]) -> bool:
    """Any value selects this path, which then accepts only exactly `1`."""
    return bool(env.get(OPT_IN_ENV, "").strip())


def suite_profile(env: Mapping[str, str], **options: Any) -> CiProfile:
    """The `verify` profile: the test role's password and no other."""
    return load_profile(dict(env), purpose="verify", **options)


def verify_database(connection: Any, profile: CiProfile) -> None:
    """Read-only: server, marker, role limits, versions, revision and grants."""
    verify.verify_target(connection, profile)
    verify.verify_extensions(connection)
    verify.verify_revision(connection, SUITE_REVISION)
    verify.verify_tester_grants(connection, SUITE_REVISION)


@contextmanager
def verified_engine(
    env: Mapping[str, str],
    *,
    engine_factory: Callable[..., Any] = create_engine,
    exists: Callable[[Path], bool] = Path.exists,
) -> Iterator[Any]:
    """An engine that can reach the run's database and nothing else, with one
    verified connection behind it."""
    profile = suite_profile(env, exists=exists)
    url = profile.url()
    engine = engine_factory(
        url,
        poolclass=NullPool,
        connect_args={"options": _OPTIONS, "connect_timeout": 10, "prepare_threshold": None},
    )
    with isolation.permitted_database(url):
        try:
            with engine.connect() as connection, connection.begin():
                connection.execute(text("SET TRANSACTION READ ONLY"))
                verify_database(connection, profile)
            yield engine
        finally:
            engine.dispose()


def open_session(
    env: Mapping[str, str],
    *,
    engine_factory: Callable[..., Any] = create_engine,
    session_factory: Callable[..., Any] = Session,
    exists: Callable[[Path], bool] = Path.exists,
) -> Generator[Any, None, None]:
    """One session on a verified connection; its outer transaction is always
    rolled back, and commits inside the test only release savepoints."""
    with verified_engine(env, engine_factory=engine_factory, exists=exists) as engine:
        connection = engine.connect()
        try:
            transaction = connection.begin()
            session = session_factory(
                bind=connection, autoflush=False, join_transaction_mode="create_savepoint"
            )
            try:
                yield session
            finally:
                session.close()
                if not transaction.is_active:
                    # Something committed or closed the outer transaction, so
                    # the test's writes may have survived it.
                    raise verify.CiVerificationError("the test's isolation was broken")
                transaction.rollback()
        finally:
            connection.close()


REFUSALS = (CiProfileRefusal, verify.CiVerificationError)
