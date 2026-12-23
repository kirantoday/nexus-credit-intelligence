from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from tests import isolation

# Before anything can read application settings or open a connection.
isolation.install()

# Importing `app.main` used to register every ORM model as a side effect, and
# some tests rely on that when run on their own. This keeps it, with no engine.
import app.models  # noqa: E402, F401
from tests import database_guard  # noqa: E402
from tests.integration import embedding_db_guard  # noqa: E402
from tests.route_isolation import (  # noqa: E402
    OfflineSession,
    UnusableStorage,
    dependency_override,
)

_DATABASE_MARKER = "requires_database"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        f"{_DATABASE_MARKER}: needs an authorized disposable database (backend/tests/README.md)",
    )


def pytest_collection_finish(session: pytest.Session) -> None:
    found = isolation.take_violations()
    if found:
        raise pytest.UsageError("live access was attempted during collection: " + "; ".join(found))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    gated = [r for r in terminalreporter.stats.get("skipped", []) if "_routes.py" in r.nodeid]
    if gated:
        terminalreporter.write_line(
            f"NOTE: {len(gated)} database route test(s) were GATED, not passed. They assert "
            "what a real query returns and need an authorized disposable database.",
            yellow=True,
        )


@pytest.fixture
def db_session() -> Iterator[object]:
    """A session on a verified disposable database, always rolled back. Skips
    unless requested; fails if requested and not demonstrably safe."""
    generator = embedding_db_guard.open_test_session(
        isolation.guard_environment(), database_guard.open_general_session
    )
    refusal = skipped = None
    try:
        session = next(generator)
    except embedding_db_guard.GuardSkip as exc:
        skipped = str(exc)
    except embedding_db_guard.GuardRefusal as exc:
        refusal = str(exc)
    if skipped is not None:
        pytest.skip(skipped)
    if refusal is not None:
        pytest.fail(f"database tests refused: {refusal}", pytrace=False)
    try:
        yield session
    finally:
        generator.close()


def _refuse_application_database() -> None:
    isolation._block("database session", "the application dependency get_db")


@pytest.fixture(autouse=True)
def _isolated_application(request: pytest.FixtureRequest) -> Iterator[None]:
    """For any test that uses the application: replaces `get_db`, so a request
    reaches either the verified test session or nothing. Also fails the test if
    anything tried to open an unauthorized connection."""
    uses_app = "client" in request.fixturenames or "app" in vars(request.module)
    if not uses_app:
        yield
    else:
        from app.db.session import get_db
        from app.main import app

        if request.node.get_closest_marker(_DATABASE_MARKER):
            session = request.getfixturevalue("db_session")

            def verified_database() -> Iterator[object]:
                # Mirrors `get_db`; a commit releases a savepoint only.
                try:
                    yield session
                    session.commit()
                except Exception:
                    session.rollback()
                    raise

            replacement = verified_database
        else:
            replacement = _refuse_application_database
        previous = app.dependency_overrides.get(get_db)
        app.dependency_overrides[get_db] = replacement
        try:
            yield
        finally:
            if previous is None:
                app.dependency_overrides.pop(get_db, None)
            else:
                app.dependency_overrides[get_db] = previous
    found = isolation.take_violations()
    if found:
        pytest.fail("unauthorized live access was attempted: " + "; ".join(found), pytrace=False)


@pytest.fixture
def offline_db() -> Iterator[OfflineSession]:
    """Replaces `get_db` with a strict substitute for one test; it must declare
    every lookup the route is expected to make."""
    from app.db.session import get_db
    from app.main import app

    session = OfflineSession()

    def substitute() -> Iterator[OfflineSession]:
        yield session

    with dependency_override(app, get_db, substitute):
        yield session
    session.verify()


@pytest.fixture
def unused_storage() -> Iterator[None]:
    """For routes that resolve the storage client before rejecting a request:
    any actual use fails the test."""
    from app.api.routes.research_documents import _get_storage_client
    from app.main import app

    with dependency_override(app, _get_storage_client, UnusableStorage):
        yield


@pytest.fixture
def client() -> Iterator[TestClient]:
    # Imported here, not at module level: `app.main` builds a database engine
    # from the application settings on import.
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
