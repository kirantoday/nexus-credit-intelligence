"""The database test run: session, boundary, selection, outcome and cleanup.

Offline. Fakes stand in for the server, so a pass shows the checks and their
order, not that PostgreSQL or a container behaves this way."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import Table
from sqlalchemy.sql.dml import Delete, Update

from app.db.base import NEXUS_SCHEMA, Base
from tests import isolation
from tests.ci_database import boundary, cleanup, run, selection, sessions
from tests.ci_database.profile import CiProfileRefusal, load_profile
from tests.integration import embedding_db_guard
from tests.unit.ci_database_support import (
    BOOTSTRAP_PASSWORD,
    MIGRATOR_PASSWORD,
    TESTER_PASSWORD,
    FakeAuthentication,
    FakeServer,
    ci_environment,
)

_BACKEND = Path(__file__).resolve().parents[2]


def _no_dotenv(_: Path) -> bool:
    return False


# --- the session fixture's path ---------------------------------------------------------------


class _Transaction:
    def __init__(self, log: list[str]) -> None:
        self.log, self.is_active = log, True

    def rollback(self) -> None:
        self.is_active = False
        self.log.append("rollback")

    def __enter__(self) -> _Transaction:
        return self

    def __exit__(self, *args: object) -> None:
        self.is_active = False


class _Connection:
    def __init__(self, server: FakeServer, log: list[str]) -> None:
        self.execute, self.log = server.execute, log

    def begin(self) -> _Transaction:
        self.log.append("begin")
        return _Transaction(self.log)

    def close(self) -> None:
        self.log.append("close")

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class _Engine:
    def __init__(self, **changes: Any) -> None:
        self.profile = load_profile(ci_environment("verify"), purpose="verify", exists=_no_dotenv)
        self.server = FakeServer(self.profile)
        self.server.revision = "0023"
        for name, value in changes.items():
            setattr(self.server, name, value)
        self.log: list[str] = []
        self.built: list[tuple[Any, dict[str, Any]]] = []

    def factory(self, url: Any, **options: Any) -> _Engine:
        self.built.append((url, options))
        return self

    def connect(self) -> _Connection:
        return _Connection(self.server, self.log)

    def dispose(self) -> None:
        self.log.append("dispose")


class _Session:
    def __init__(self, bind: Any, **options: Any) -> None:
        self.bind, self.options = bind, options

    def close(self) -> None:
        self.bind.log.append("session closed")


def _open(engine: _Engine, env: dict[str, str]) -> Generator[Any, None, None]:
    return sessions.open_session(
        env, engine_factory=engine.factory, session_factory=_Session, exists=_no_dotenv
    )


def test_a_verified_run_yields_a_session_that_is_always_rolled_back() -> None:
    engine = _Engine()
    generator = _open(engine, ci_environment("verify"))
    session = next(generator)
    assert session.options["join_transaction_mode"] == "create_savepoint"
    ((url, options),) = engine.built
    assert (url.username, url.host, url.port) == ("nexus_ci_tester", "127.0.0.1", 55432)
    assert "search_path=nexus,public" in options["connect_args"]["options"]
    assert engine.server.statements[0] == "SET TRANSACTION READ ONLY"
    assert engine.server.writes() == []
    generator.close()
    assert engine.log[-4:] == ["session closed", "rollback", "close", "dispose"]
    assert isolation.take_violations() == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"cluster": "nexus-ci-" + "0" * 32}, "not started by this run"),
        ({"database": "postgres"}, "not the expected one"),
        ({"user": "nexus_ci_bootstrap"}, "connected role"),
        ({"owner": "someone"}, "database owner"),
        ({"comment": None}, "marker"),
        ({"version": "170006"}, "server version"),
        ({"extensions": [("vector", "0.8.0", "public")]}, "extensions, versions or schemas"),
        ({"revision": "0022"}, "recorded revision"),
        ({"extra_schemas": {"reporting"}}, "schemas are not"),
        ({"role_attributes": (True, False, False, False, False)}, "elevated attributes"),
        ({"memberships": 1}, "member of another role"),
        ({"tester_can": {"public:CREATE"}}, "can create objects"),
    ],
)
def test_no_session_exists_unless_the_database_is_this_runs(
    change: dict[str, Any], reason: str
) -> None:
    good = _open(_Engine(), ci_environment("verify"))
    next(good)  # the unchanged server is accepted
    good.close()
    engine = _Engine(**change)
    with pytest.raises(sessions.REFUSALS, match=reason):
        next(_open(engine, ci_environment("verify")))
    assert "session closed" not in engine.log and engine.log[-1] == "dispose"


@pytest.mark.parametrize(
    "extra",
    [
        "DATABASE_URL",
        "SUPABASE_SERVICE_KEY",
        "OPENAI_API_KEY",
        "PGHOSTADDR",
        "NEXUS_CI_BOOTSTRAP_PASSWORD",
        "NEXUS_CI_MIGRATOR_PASSWORD",
    ],
)
def test_privileged_or_external_configuration_builds_no_engine(extra: str) -> None:
    engine = _Engine()
    env = ci_environment("verify", **{extra: BOOTSTRAP_PASSWORD})
    with pytest.raises(CiProfileRefusal, match=extra):
        next(_open(engine, env))
    assert engine.built == []


def test_the_ordinary_contract_is_used_unless_the_ci_database_is_asked_for() -> None:
    used: list[dict[str, str]] = []

    def ordinary(env: Any) -> Any:
        used.append(env)
        return "ordinary"

    assert embedding_db_guard.open_test_session({}, ordinary) == "ordinary"
    assert used == [{}]
    generator = embedding_db_guard.open_test_session({"NEXUS_ALLOW_EPHEMERAL_CI_DB": "1"}, ordinary)
    with pytest.raises(embedding_db_guard.GuardRefusal, match="CI"):
        next(generator)
    assert len(used) == 1  # no fallback after a refusal


# --- retiring the migration role -------------------------------------------------------------


def test_the_migration_role_removes_its_own_password(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = load_profile(ci_environment("migrate"), purpose="retire", exists=_no_dotenv)
    server = FakeServer(profile)
    server.revision = "0023"
    engine = _Engine()
    engine.server = server
    server.authentication = signing_in = FakeAuthentication()
    code = run.main(
        ["retire"], engine_factory=engine.factory, env=ci_environment("migrate"), probing=signing_in
    )
    assert code == 0 and signing_in.passwords["nexus_ci_migrator"] is None
    # Tried without a password and with the retired one.
    assert signing_in.attempts == [("nexus_ci_migrator", False), ("nexus_ci_migrator", True)]
    assert server.writes() == ["ALTER ROLE nexus_ci_migrator PASSWORD NULL"]
    assert MIGRATOR_PASSWORD not in capsys.readouterr().out


# --- the boundary around the test process -----------------------------------------------------

_PROC = {
    "/proc/self/status": "Uid:\t65534\t65534\t65534\t65534\nCapEff:\t0000000000000000\n"
    "NoNewPrivs:\t1\n",
    "/proc/net/route": "Iface\tDestination\tGateway\n",
    "/proc/net/ipv6_route": "00000000000000000000000000000001 80 0 0 0 0 0 0 0 lo\n",
    "/proc/mounts": "overlay / overlay ro,relatime 0 0\n"
    "tmpfs /tmp tmpfs rw,nosuid,nodev,noexec 0 0\n",
}


def _problems(env: dict[str, str] | None = None, present: str = "", **proc: str) -> list[str]:
    files = {**_PROC, **{f"/proc/{k.replace('_', '/', 1)}": v for k, v in proc.items()}}
    return boundary.boundary_problems(
        env or {}, read=files.__getitem__, exists=lambda path: path == present
    )


def test_the_reviewed_container_satisfies_the_boundary() -> None:
    assert _problems({"NEXUS_CI_TESTER_PASSWORD": TESTER_PASSWORD}) == []


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"present": "/var/run/docker.sock"}, "docker.sock"),
        ({"present": "/home/runner"}, "/home/runner"),
        ({"env": {"GITHUB_TOKEN": "x"}}, "GITHUB_TOKEN"),
        ({"env": {"NEXUS_CI_BOOTSTRAP_PASSWORD": "x"}}, "BOOTSTRAP"),
        ({"env": {"NEXUS_CI_MIGRATOR_PASSWORD": "x"}}, "MIGRATOR"),
        ({"self_status": "Uid:\t0\t0\t0\t0\nCapEff:\t0\nNoNewPrivs:\t1\n"}, "root"),
        ({"self_status": "Uid:\t1\t1\t1\t1\nCapEff:\t4\nNoNewPrivs:\t1\n"}, "capabilities"),
        ({"self_status": "Uid:\t1\t1\t1\t1\nCapEff:\t0\nNoNewPrivs:\t0\n"}, "escalation"),
        ({"net_route": "Iface\neth0\t00000000\t010011AC\n"}, "IPv4"),
        ({"net_ipv6_route": "00 00 eth0\n"}, "IPv6"),
        ({"mounts": _PROC["/proc/mounts"].replace("overlay ro", "overlay rw")}, "writable"),
        ({"mounts": "overlay / overlay ro 0 0\n"}, "/tmp is not"),
        ({"mounts": _PROC["/proc/mounts"].replace(",noexec", "")}, "/tmp allows"),
        ({"mounts": _PROC["/proc/mounts"] + "shm /dev/shm tmpfs rw 0 0\n"}, "shared memory"),
    ],
)
def test_each_missing_restriction_is_reported(kwargs: dict[str, Any], reason: str) -> None:
    found = _problems(**kwargs)
    assert len(found) == 1 and reason in found[0], found
    assert "x" != found[0]


def test_an_uninspectable_process_is_not_assumed_safe() -> None:
    def unreadable(path: str) -> str:
        raise OSError(path)

    found = boundary.boundary_problems({}, read=unreadable, exists=lambda _: False)
    assert found == ["the process boundary could not be inspected"]


# --- selection and outcome --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fixtures", "marker", "eligible"),
    [
        (["db_session"], False, True),
        (["queue", "embedding_db_session"], False, True),
        (["client"], True, True),
        (["client"], False, False),
        (["db_session", "sec_http_client"], False, False),
        (["embedding_db_session", "live_llm_provider"], False, False),
        (["client", "fred_api_key"], True, False),
    ],
)
def test_eligibility_needs_a_database_and_no_live_provider(
    fixtures: list[str], marker: bool, eligible: bool
) -> None:
    assert selection.is_eligible(fixtures, database_marker=marker) is eligible


@pytest.mark.parametrize(
    ("eligible", "manifest", "reason"),
    [
        (["a", "b"], ["a", "b"], None),
        ([], [], "manifest is empty"),
        (["a"], ["a", "a"], "repeats"),
        (["a"], ["a", "b"], "not collected: b"),
        (["a", "c"], ["a"], "not reviewed: c"),
    ],
)
def test_the_selection_must_equal_the_reviewed_manifest(
    eligible: list[str], manifest: list[str], reason: str | None
) -> None:
    found = selection.selection_problems(eligible, manifest)
    assert (found == []) if reason is None else (reason in found[0])


@pytest.mark.parametrize(
    ("selected", "passed", "not_passed", "ok"),
    [(3, 3, [], True), (0, 0, [], False), (3, 2, [], False), (3, 3, ["a"], False)],
)
def test_only_every_selected_test_passing_is_a_pass(
    selected: int, passed: int, not_passed: list[str], ok: bool
) -> None:
    assert (selection.outcome_problems(selected, passed, not_passed) == []) is ok


@pytest.mark.parametrize(
    ("reports", "leftover", "status"),
    [
        (["passed", "passed"], [], 0),
        (["passed", "skipped"], [], 1),
        (["passed", "xfail"], [], 1),
        (["passed", "teardown-failed"], [], 1),
        (["passed", "passed"], ["rows left behind in issuer"], 1),
    ],
)
def test_the_run_fails_on_skips_failures_and_leftover_rows(
    monkeypatch: pytest.MonkeyPatch, reports: list[str], leftover: list[str], status: int
) -> None:
    suite = selection.Suite()
    suite.selected = {"t0", "t1"}
    monkeypatch.setattr(selection, "_leftover_rows", lambda: leftover)
    for index, kind in enumerate(reports):
        report = SimpleNamespace(
            nodeid=f"t{index}",
            when="setup" if kind == "skipped" else "call",
            skipped=kind in ("skipped", "xfail"),
            passed=kind in ("passed", "teardown-failed"),
            failed=False,
        )
        suite.pytest_runtest_logreport(report)
        if kind == "teardown-failed":
            suite.pytest_runtest_logreport(
                SimpleNamespace(
                    nodeid=f"t{index}", when="teardown", skipped=False, passed=False, failed=True
                )
            )
    session = SimpleNamespace(
        config=SimpleNamespace(option=SimpleNamespace(collectonly=False)), exitstatus=0
    )
    suite.pytest_sessionfinish(cast(pytest.Session, session), 0)
    assert session.exitstatus == status


def _collect(*paths: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--collect-only", "-q"]
    command += ["-p", "tests.ci_database.selection", "--ci-database-suite", *paths]
    return subprocess.run(command, cwd=_BACKEND, capture_output=True, text=True, timeout=240)


def test_the_manifest_matches_what_the_suite_would_select() -> None:
    """Runs collection only, so ordinary CI notices a changed test inventory."""
    routes = sorted(p.as_posix() for p in Path("tests").glob("test_*_routes.py"))
    result = _collect("tests/integration", *routes)
    assert result.returncode == 0, result.stdout[-800:] + result.stderr[-800:]
    chosen = [line for line in result.stdout.splitlines() if "::" in line]
    assert sorted(chosen) == sorted(selection.read_manifest())
    assert chosen[-1].startswith("tests/integration/test_embedding_claim_concurrency.py")
    assert not any("live" in line.split("::")[0] for line in chosen)


def test_a_partial_collection_is_refused() -> None:
    result = _collect("tests/integration/test_issuer_repository.py")
    assert result.returncode != 0
    assert "selection refused" in result.stdout + result.stderr


# --- removing committed rows ------------------------------------------------------------------


class _Rows:
    def __init__(self) -> None:
        self.data: dict[str, set[tuple[Any, ...]]] = {}
        self.changes: list[tuple[str, str]] = []

    def execute(self, statement: Any) -> Any:
        if isinstance(statement, Delete | Update):
            assert isinstance(statement.table, Table)
            assert statement.table.schema == NEXUS_SCHEMA and statement.whereclause is not None
            kind = "delete" if isinstance(statement, Delete) else "update"
            self.changes.append((kind, statement.table.name))
            return []
        return iter(self.data.get(str(statement.selected_columns[0]).split(".")[-2], set()))

    def commit(self) -> None:
        self.changes.append(("commit", ""))

    def rollback(self) -> None:
        return None


def test_only_rows_created_since_the_snapshot_are_removed_children_first() -> None:
    session = _Rows()
    session.data = {"issuer": {(1,)}}
    before = cleanup.snapshot(session)
    session.data = {
        "issuer": {(1,), (2,)},
        "provenance": {(3,)},
        "raw_provider_payload": {(4,)},
        "document_chunk": {(5,)},
        "research_document": {(6,)},
    }
    assert cleanup.remove_new_rows(session, before) == 5
    assert session.changes[0] == ("update", "raw_provider_payload")  # break the cycle first
    deleted = [name for kind, name in session.changes if kind == "delete"]
    assert deleted.index("document_chunk") < deleted.index("research_document")
    assert deleted.index("research_document") < deleted.index("issuer")
    assert deleted.index("provenance") < deleted.index("raw_provider_payload")
    assert set(deleted) == set(session.data) and session.changes[-1] == ("commit", "")
    assert set(deleted) <= {t.name for t in Base.metadata.tables.values()}


def test_nothing_is_deleted_when_nothing_is_new() -> None:
    session = _Rows()
    session.data = {"issuer": {(1,)}}
    assert cleanup.remove_new_rows(session, cleanup.snapshot(session)) == 0
    assert session.changes == [("commit", "")]


@contextmanager
def _failing() -> Iterator[None]:
    raise RuntimeError("driver text with a target")
    yield


def test_an_uncheckable_database_is_reported_without_driver_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "verified_engine", lambda env: _failing())
    assert selection._leftover_rows() == ["leftover rows could not be checked (RuntimeError)"]


# --- restoration around a committing test -----------------------------------------------------


@pytest.fixture
def clean_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cleanup, "_dirty", [])


def test_a_committing_test_leaves_the_baseline_and_releases_first(clean_latch: None) -> None:
    session = _Rows()
    session.data = {"issuer": {(1,)}}
    order: list[str] = []

    def release() -> None:
        order.append("released")
        session.data = {"issuer": {(1,)}}  # what the delete would leave

    with cleanup.restored(session, require_empty=False, release=release):
        session.data = {"issuer": {(1,), (2,)}}
    assert order == ["released"] and cleanup._dirty == []


def test_leftover_rows_fail_the_test_and_every_later_one(clean_latch: None) -> None:
    session = _Rows()  # its deletes change nothing, so the new row remains
    with pytest.raises(cleanup.CleanupError, match="not restored in issuer"):
        with cleanup.restored(session, require_empty=True):
            session.data = {"issuer": {(2,)}}
    with pytest.raises(cleanup.CleanupError, match="earlier test"):
        with cleanup.restored(_Rows(), require_empty=True):
            raise AssertionError("must not run")


def test_an_unclean_baseline_stops_the_test_before_it_runs(clean_latch: None) -> None:
    session = _Rows()
    session.data = {"issuer": {(9,)}}
    with pytest.raises(cleanup.CleanupError, match="baseline"):
        with cleanup.restored(session, require_empty=True):
            raise AssertionError("must not run")
    assert not [c for c in session.changes if c[0] == "delete"]


def test_a_cleanup_failure_keeps_the_original_failure(clean_latch: None) -> None:
    def broken() -> None:
        raise ConnectionError("driver text")

    with pytest.raises(cleanup.CleanupError, match="ConnectionError") as raised:
        with cleanup.restored(_Rows(), require_empty=True, release=broken):
            raise KeyError("the test's own failure")
    assert isinstance(raised.value.__cause__, ConnectionError)
    assert isinstance(raised.value.__cause__.__context__, KeyError)
    assert "driver text" not in str(raised.value)


def test_a_test_that_ends_its_outer_transaction_is_reported() -> None:
    opened: list[_Transaction] = []

    class Recording(_Engine):
        def connect(self) -> _Connection:
            connection = super().connect()

            class Watched(_Connection):
                def begin(self) -> _Transaction:
                    opened.append(super().begin())
                    return opened[-1]

            return Watched(self.server, connection.log)

    generator = _open(Recording(), ci_environment("verify"))
    next(generator)
    opened[-1].is_active = False  # as a stray commit would leave it
    with pytest.raises(sessions.verify.CiVerificationError, match="isolation was broken"):
        generator.close()
