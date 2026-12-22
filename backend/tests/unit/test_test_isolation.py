"""Repository-wide test isolation (Phase 2A.2A.1): database, route and live
provider gates. Fakes and synthetic values only; the few real connection
attempts here are the ones that must be refused before anything is sent."""

from __future__ import annotations

import ast
import asyncio
import os
import socket
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from app.config import Settings
from app.db import session as app_session
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from tests import conftest as root
from tests import database_guard, isolation
from tests.integration import conftest as integration
from tests.integration import embedding_db_guard as base
from tests.unit.test_embedding_db_guard import (
    DATABASE,
    HOST,
    MARKER,
    PASSWORD,
    URL,
    Engine,
    Inspector,
    Sessions,
)
from tests.unit.test_embedding_db_guard import env as embedding_env

TESTS = Path(__file__).parents[1]
SYNTHETIC_KEY = "sk-synthetic-0123456789"


def general_env(**overrides: str | None) -> dict[str, str]:
    values: dict[str, str | None] = {
        "NEXUS_ALLOW_DB_TESTS": "1",
        "NEXUS_TEST_DATABASE_URL": URL,
        "NEXUS_TEST_EXPECTED_HOST": HOST,
        "NEXUS_TEST_EXPECTED_DATABASE": DATABASE,
        "NEXUS_TEST_CONFIRM_DISPOSABLE": f"disposable:{HOST}/{DATABASE}",
        "NEXUS_TEST_DATABASE_MARKER": MARKER,
    }
    values.update(overrides)
    return {k: v for k, v in values.items() if v is not None}


class GeneralInspector(Inspector):
    def __init__(self) -> None:
        super().__init__("0023")
        self.tables = [*self.tables, "security"]


def open_general(values: dict[str, str], engine: Engine, sessions: Sessions, **extra: Any) -> Any:
    inspector = extra.pop("inspector", None) or GeneralInspector()
    return database_guard.open_general_session(
        values,
        engine_factory=engine.factory,
        inspector_factory=lambda _c: inspector,
        session_factory=sessions,
    )


def function_of(fixture: Any) -> Any:
    return getattr(fixture, "__wrapped__", None) or fixture._get_wrapped_function()


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith(("NEXUS_ALLOW_", "NEXUS_TEST_")):
            monkeypatch.delenv(name)
    yield


def blocked() -> list[str]:
    """Takes the recorded violations, so a deliberate one does not fail here."""
    return isolation.take_violations()


# --- application credentials and dotenv ----------------------------------------------------------


def test_application_credentials_are_removed_and_only_refusal_values_are_kept() -> None:
    environ = {
        "DATABASE_URL": URL,
        "direct_database_url": URL,
        "ANTHROPIC_API_KEY": SYNTHETIC_KEY,
        "SEC_USER_AGENT": "someone",
        "PATH": "x",
        "NEXUS_TEST_FRED_API_KEY": "kept",
    }
    kept = isolation.capture_and_remove(environ)
    assert environ == {"PATH": "x", "NEXUS_TEST_FRED_API_KEY": "kept"}
    assert kept == {"DATABASE_URL": URL, "DIRECT_DATABASE_URL": URL}


def test_this_process_has_no_application_database_and_cannot_build_one() -> None:
    assert not {n.upper() for n in os.environ} & set(isolation.APPLICATION_VARIABLES)
    assert app_session.SessionLocal is None
    with pytest.raises(RuntimeError, match="DATABASE_URL is not configured"):
        next(get_db())


def test_a_dotenv_file_cannot_supply_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        f"DATABASE_URL={URL}\nANTHROPIC_API_KEY={SYNTHETIC_KEY}\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    settings = Settings()
    assert settings.database_url is None and settings.anthropic_api_key is None


def test_the_embedding_guard_still_refuses_a_removed_application_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(isolation._captured, "DATABASE_URL", URL)
    for name, value in embedding_env().items():
        monkeypatch.setenv(name, value)
    with pytest.raises(base.GuardRefusal, match="application itself"):
        base.load_config(isolation.guard_environment())


# --- general database authorization --------------------------------------------------------------


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"DATABASE_URL": URL},
        {"DIRECT_DATABASE_URL": URL},
        general_env(NEXUS_ALLOW_DB_TESTS=None),
    ],
    ids=["nothing", "application-url", "direct-url", "configured-but-not-requested"],
)
def test_database_tests_are_off_unless_requested(values: dict[str, str]) -> None:
    engine = Engine()
    with pytest.raises(base.GuardSkip, match="NEXUS_ALLOW_DB_TESTS"):
        next(open_general(values, engine, Sessions()))
    assert engine.created == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"NEXUS_TEST_DATABASE_URL": None},
        {"NEXUS_TEST_CONFIRM_DISPOSABLE": None},
        {"NEXUS_TEST_CONFIRM_DISPOSABLE": "yes"},
        {"NEXUS_TEST_EXPECTED_HOST": None},
        {"NEXUS_TEST_EXPECTED_HOST": "db.other.supabase.co"},
        {"NEXUS_TEST_EXPECTED_DATABASE": "other"},
        {"NEXUS_TEST_DATABASE_URL": "not a url"},
        {"NEXUS_TEST_DATABASE_URL": URL + "&host=db.prod.supabase.co"},
        {"NEXUS_TEST_DATABASE_URL": URL.replace("require", "disable")},
        {"NEXUS_TEST_DATABASE_MARKER": None},
        {"PGHOSTADDR": "10.0.0.1"},
        {"DATABASE_URL": URL},
    ],
)
def test_requested_but_unsafe_database_settings_fail_before_any_engine(
    overrides: dict[str, str | None],
) -> None:
    engine, values = Engine(), general_env(**overrides)
    with pytest.raises(base.GuardRefusal) as info:
        next(open_general(values, engine, Sessions()))
    assert engine.created == []
    for secret in (PASSWORD, "s3cret", MARKER, "://"):
        assert secret not in str(info.value)


@pytest.mark.parametrize(
    "engine",
    [
        Engine(database="other"),
        Engine(marker=None),
        Engine(versions=("0024",)),
        Engine(versions=("0019",)),
        Engine(fail_on="current_database"),
        Engine(connect_fails=True),
    ],
    ids=["identity", "no-marker", "future", "old", "query", "connect"],
)
def test_an_unverified_server_is_refused_with_no_session(engine: Engine) -> None:
    sessions = Sessions()
    with pytest.raises(base.GuardRefusal):
        next(open_general(general_env(), engine, sessions))
    assert sessions.opened == 0 and engine.disposed


def test_a_missing_released_table_is_refused_without_the_embedding_schema_being_needed() -> None:
    inspector = GeneralInspector()
    inspector.tables.remove("security")
    with pytest.raises(base.GuardRefusal, match="security"):
        next(open_general(general_env(), Engine(), Sessions(), inspector=inspector))
    released = GeneralInspector()
    released.tables = [t for t in released.tables if "embedding" not in t and "approval" not in t]
    engine = Engine(versions=("0020",))
    assert next(open_general(general_env(), engine, Sessions(), inspector=released))


def test_a_verified_session_is_bound_contained_and_cleaned_up_after_a_failure() -> None:
    engine, sessions, seen = Engine(), Sessions(), {}

    def factory(**kwargs: Any) -> Sessions:
        seen.update(kwargs)
        return sessions(**kwargs)

    generator = database_guard.open_general_session(
        general_env(),
        engine_factory=engine.factory,
        inspector_factory=lambda _c: GeneralInspector(),
        session_factory=factory,
    )
    next(generator)
    assert seen["join_transaction_mode"] == "create_savepoint" and seen["bind"] is not None
    with pytest.raises(RuntimeError, match="test failed"):
        generator.throw(RuntimeError("test failed"))
    assert engine.log[-2:] == ["ROLLBACK", "CLOSE"] and sessions.closed == 1 and engine.disposed
    assert isolation._permitted_databases == []


def test_the_driver_is_permitted_only_while_a_verified_session_is_held() -> None:
    generator = open_general(general_env(), Engine(), Sessions())
    next(generator)
    target = {"host": HOST, "port": 5432, "dbname": DATABASE, "user": "tester"}
    isolation.check_database_connection("", target)
    for other in (
        {**target, "host": "db.prod.supabase.co"},
        {**target, "dbname": "other"},
        {**target, "hostaddr": "10.0.0.1"},
    ):
        with pytest.raises(isolation.LiveAccessBlocked):
            isolation.check_database_connection("", other)
    generator.close()
    with pytest.raises(isolation.LiveAccessBlocked):
        isolation.check_database_connection("", target)
    assert len(blocked()) == 4


def test_the_two_database_authorizations_are_independent() -> None:
    with pytest.raises(base.GuardSkip):
        next(open_general(embedding_env(), Engine(), Sessions()))
    with pytest.raises(base.GuardSkip):
        base.load_config(general_env())


@pytest.mark.parametrize(
    "attempt",
    [
        lambda: psycopg.connect(host="db.prod.supabase.co", port=5432, dbname="postgres"),
        lambda: psycopg.connect("postgresql://u:p@db.prod.supabase.co/postgres"),
        lambda: psycopg.connect(),
        lambda: create_engine(URL).connect(),
    ],
    ids=["keywords", "conninfo", "default-local", "sqlalchemy-engine"],
)
def test_an_unverified_driver_connection_is_blocked(attempt: Any) -> None:
    with pytest.raises(isolation.LiveAccessBlocked):
        attempt()
    assert [v.split()[0] for v in blocked()] == ["database"]


# --- the shared fixture and the application ------------------------------------------------------


def test_the_shared_db_session_skips_by_default_and_fails_when_requested_but_unsafe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    function = function_of(root.db_session)
    with pytest.raises(pytest.skip.Exception):
        next(function())
    monkeypatch.setenv("NEXUS_ALLOW_DB_TESTS", "1")
    with pytest.raises(pytest.fail.Exception, match="NEXUS_TEST_DATABASE_URL"):
        next(function())


def fake_request(*, marked: bool, session: Any = None, names: tuple[str, ...] = ("client",)) -> Any:
    return SimpleNamespace(
        fixturenames=list(names),
        module=SimpleNamespace(),
        node=SimpleNamespace(get_closest_marker=lambda _n: object() if marked else None),
        getfixturevalue=lambda _n: session,
    )


@pytest.mark.parametrize("fails", [False, True])
def test_the_dependency_override_is_applied_and_then_restored(fails: bool) -> None:
    sentinel = object()
    before = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = sentinel  # type: ignore[assignment]
    try:
        generator = function_of(root._isolated_application)(fake_request(marked=False))
        next(generator)
        assert app.dependency_overrides[get_db] is root._refuse_application_database
        with pytest.raises(RuntimeError if fails else StopIteration):
            generator.throw(RuntimeError()) if fails else next(generator)
        assert app.dependency_overrides[get_db] is sentinel
    finally:
        if before is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = before


def test_a_marked_route_test_gets_only_the_verified_session() -> None:
    log: list[str] = []
    session = SimpleNamespace(
        commit=lambda: log.append("commit"), rollback=lambda: log.append("rollback")
    )
    generator = function_of(root._isolated_application)(fake_request(marked=True, session=session))
    next(generator)
    dependency = app.dependency_overrides[get_db]
    ok = dependency()
    assert next(ok) is session
    with pytest.raises(StopIteration):
        next(ok)
    bad = dependency()
    next(bad)
    with pytest.raises(ValueError):
        bad.throw(ValueError())
    assert log == ["commit", "rollback"]
    with pytest.raises(StopIteration):
        next(generator)


def test_an_unmarked_request_cannot_reach_any_database(client: TestClient) -> None:
    with pytest.raises(isolation.LiveAccessBlocked):
        client.get("/api/credit-universe")
    assert blocked() == ["database session the application dependency get_db"]


def test_a_client_built_without_the_shared_fixture_is_covered_too() -> None:
    # this module holds `app`, so the override applies without `client`
    with TestClient(app) as own_client:
        with pytest.raises(isolation.LiveAccessBlocked):
            own_client.get("/api/market-context")
    blocked()


def test_a_swallowed_attempt_still_fails_the_test() -> None:
    generator = function_of(root._isolated_application)(fake_request(marked=False, names=()))
    next(generator)
    try:
        socket.create_connection(("192.0.2.1", 443), timeout=1)
    except OSError:
        pass  # application code often does exactly this
    with pytest.raises(pytest.fail.Exception, match="unauthorized live access"):
        next(generator)


def test_an_attempt_during_collection_stops_the_run() -> None:
    isolation._violations.append("network connection x")
    with pytest.raises(pytest.UsageError, match="during collection"):
        root.pytest_collection_finish(SimpleNamespace())  # type: ignore[arg-type]


# Route tests that assert what a real query returns. Changing this list is a
# decision about database coverage, not a way to make a test pass.
_DATABASE_ROUTE_TESTS = {
    "test_document_extraction_routes.py::"
    "test_list_extractions_for_unknown_document_returns_empty_list",
    "test_research_documents_routes.py::test_list_documents_returns_200_with_summary_fields",
    "test_research_notes_routes.py::"
    "test_list_notes_without_issuer_id_returns_200_with_issuer_fields",
    "test_research_notes_routes.py::test_list_notes_with_issuer_id_scopes_results",
    "test_research_notes_routes.py::test_list_notes_with_unknown_issuer_id_returns_empty_list",
    "test_search_routes.py::test_search_returns_200_with_expected_shape",
    "test_search_routes.py::test_search_group_entity_types_are_within_the_approved_set",
}


def test_every_route_test_is_either_gated_or_isolated_and_never_both() -> None:
    gated: set[str] = set()
    total = 0
    for path in sorted(TESTS.glob("test_*_routes.py")):
        source = path.read_text(encoding="utf-8")
        assert "pytestmark" not in source  # gates are per test, and visible there
        for node in ast.parse(source).body:
            if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
                continue
            total += 1
            marked = any(
                "requires_database" in ast.unparse(decorator) for decorator in node.decorator_list
            )
            isolated = "offline_db" in [argument.arg for argument in node.args.args]
            assert marked != isolated, f"{path.name}::{node.name}"
            if marked:
                gated.add(f"{path.name}::{node.name}")
    assert gated == _DATABASE_ROUTE_TESTS
    assert total == 27  # none of the historical tests has disappeared


def test_the_application_has_no_background_tasks_or_startup_work_to_isolate() -> None:
    sources = [p.read_text(encoding="utf-8") for p in (TESTS.parent / "app").rglob("*.py")]
    assert not any("BackgroundTasks" in s or "add_task(" in s for s in sources)
    tree = ast.parse((TESTS.parent / "app" / "main.py").read_text(encoding="utf-8"))
    lifespan = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef))
    assert [type(n).__name__ for n in lifespan.body] == ["Expr"]


def test_models_are_still_registered_and_migration_heads_are_unchanged() -> None:
    assert "nexus.issuer" in Base.metadata.tables
    versions = sorted(p.name[:4] for p in (TESTS.parent / "alembic" / "versions").glob("0*.py"))
    assert versions[-1] == "0020"


# --- network -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "attempt",
    [
        lambda: socket.create_connection(("192.0.2.1", 443), timeout=1),
        lambda: socket.create_connection(("127.0.0.1", 50001), timeout=1),
        lambda: socket.getaddrinfo("api.anthropic.com", 443),
        lambda: socket.socket().connect_ex(("192.0.2.1", 5432)),
        lambda: httpx.get("https://www.sec.gov/"),
    ],
    ids=["address", "loopback", "lookup", "connect_ex", "incomplete-mock"],
)
def test_unauthorized_network_access_is_blocked(attempt: Any) -> None:
    with pytest.raises((isolation.LiveAccessBlocked, httpx.HTTPError)):
        attempt()
    assert blocked()


def test_in_process_and_mocked_clients_still_work() -> None:
    async def work() -> int:
        await asyncio.sleep(0)
        return 1

    assert asyncio.run(work()) == 1  # the event loop's socket pair is allowed
    left, right = socket.socketpair()
    left.close()
    right.close()
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True}))
    with httpx.Client(transport=transport) as mocked:
        assert mocked.get("https://www.sec.gov/").json() == {"ok": True}
    assert blocked() == []


# --- live providers ------------------------------------------------------------------------------

PROVIDER_FIXTURES = [
    ("sec_http_client", "sec"),
    ("openfigi_http_client", "openfigi"),
    ("fred_http_client", "fred"),
    ("fred_api_key", "fred"),
    ("courtlistener_http_client", "courtlistener"),
    ("live_llm_provider", "anthropic"),
]


def use(name: str) -> Any:
    return next(function_of(getattr(integration, name))())


@pytest.mark.parametrize(("fixture", "provider"), PROVIDER_FIXTURES)
def test_providers_are_off_even_when_credentials_are_configured(
    monkeypatch: pytest.MonkeyPatch, fixture: str, provider: str
) -> None:
    for name in ("SEC_USER_AGENT", "FRED_API_KEY", "ANTHROPIC_API_KEY", "NEXUS_TEST_FRED_API_KEY"):
        monkeypatch.setenv(name, SYNTHETIC_KEY)
    with pytest.raises(pytest.skip.Exception, match=provider):
        use(fixture)


@pytest.mark.parametrize("value", ["1", "all", "sec,unknown", "true"])
def test_a_vague_provider_authorization_fails(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(isolation.LIVE_PROVIDERS_ENV, value)
    with pytest.raises(pytest.fail.Exception, match="comma-separated"):
        use("sec_http_client")


@pytest.mark.parametrize(("fixture", "provider"), PROVIDER_FIXTURES)
def test_an_authorized_provider_without_dedicated_settings_fails(
    monkeypatch: pytest.MonkeyPatch, fixture: str, provider: str
) -> None:
    monkeypatch.setenv(isolation.LIVE_PROVIDERS_ENV, provider)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SYNTHETIC_KEY)  # never a fallback
    with pytest.raises(pytest.fail.Exception, match="NEXUS_TEST_") as info:
        use(fixture)
    assert SYNTHETIC_KEY not in str(info.value)


def test_authorizing_one_provider_opens_only_its_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(isolation.LIVE_PROVIDERS_ENV, "sec")
    monkeypatch.setenv("NEXUS_TEST_HTTP_USER_AGENT", "synthetic test@example.invalid")
    generator = function_of(integration.sec_http_client)()
    next(generator)
    assert set(isolation._permitted_hosts) == set(isolation.PROVIDER_HOSTS["sec"])
    with pytest.raises(isolation.LiveAccessBlocked):
        socket.getaddrinfo("api.anthropic.com", 443)
    with pytest.raises(isolation.LiveAccessBlocked):
        psycopg.connect(host=HOST, port=5432, dbname=DATABASE, user="tester")
    with pytest.raises(pytest.skip.Exception):
        use("live_llm_provider")
    generator.close()
    assert isolation._permitted_hosts == []
    assert len(blocked()) == 2


def test_an_authorized_host_resolves_and_is_revoked_afterwards() -> None:
    with isolation.permitted_hosts(("localhost",)):
        assert socket.getaddrinfo("localhost", 50002)
        assert isolation._permitted_addresses
    assert not isolation._permitted_addresses
    with pytest.raises(isolation.LiveAccessBlocked):
        socket.getaddrinfo("localhost", 50002)
    blocked()


def test_database_authorization_does_not_enable_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in general_env().items():
        monkeypatch.setenv(name, value)
    with pytest.raises(pytest.skip.Exception):
        use("sec_http_client")


def test_provider_authorization_does_not_enable_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(isolation.LIVE_PROVIDERS_ENV, ",".join(isolation.PROVIDER_HOSTS))
    with pytest.raises(pytest.skip.Exception, match="NEXUS_ALLOW_DB_TESTS"):
        next(function_of(root.db_session)())
