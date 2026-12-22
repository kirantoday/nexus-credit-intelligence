"""Offline tests for the embedding database test guard (Phase 2A.2A).

Engine, connection and inspector are fakes: no database, no network, no real
credential. They prove the guard's decisions and ordering, not what PostgreSQL
or SQLAlchemy's inspector return from a real server."""

from __future__ import annotations

import ast
import traceback
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import app.models  # noqa: F401 - populates the ORM metadata
from app.db.base import Base
from tests.integration import embedding_db_guard as guard

HOST = "db.disposable-ref.supabase.co"
DATABASE = "postgres"
PASSWORD = "s3cret-p@ss word"
MARKER = "nexus-disposable:0123456789abcdef0123"
URL = f"postgresql+psycopg://tester:s3cret-p%40ss%20word@{HOST}:5432/{DATABASE}?sslmode=require"

NEW_0023_COLUMNS = (
    "retry_not_before",
    "provider_wide",
    "hold_reason",
    "held_at",
    "released_at",
    "released_by",
)
NEW_0023_CHECKS = (
    "ck_document_embedding_job_held_has_reason",
    "ck_document_embedding_job_delay_only_when_pending",
    "ck_document_embedding_job_provider_wide_only_pending_or_held",
)
PARENT_TABLES = (
    "issuer",
    "provenance",
    "raw_provider_payload",
    "research_document",
    "document_extraction",
    "document_chunk",
    "audit_event",
)
NEW_TABLES = (
    "public_document_approval",
    "document_embedding_job",
    "document_chunk_embedding",
    "embedding_call_log",
)


def env(**overrides: str | None) -> dict[str, str]:
    values: dict[str, str | None] = {
        "NEXUS_ALLOW_EMBEDDING_DB_TESTS": "1",
        "NEXUS_EMBEDDING_TEST_DATABASE_URL": URL,
        "NEXUS_EMBEDDING_TEST_EXPECTED_HOST": HOST,
        "NEXUS_EMBEDDING_TEST_EXPECTED_DATABASE": DATABASE,
        "NEXUS_EMBEDDING_TEST_CONFIRM_DISPOSABLE": f"disposable:{HOST}/{DATABASE}",
        "NEXUS_EMBEDDING_TEST_MARKER": MARKER,
    }
    values.update(overrides)
    return {k: v for k, v in values.items() if v is not None}


class Inspector:
    """The subset of SQLAlchemy's `Inspector` the guard uses, for a revision."""

    def __init__(self, revision: str = "0023") -> None:
        tables = list(PARENT_TABLES)
        if revision >= "0021":
            tables.append(NEW_TABLES[0])
        if revision >= "0022":
            tables.extend(NEW_TABLES[1:])
        self.schemas = ["public", "nexus"]
        self.tables = [*tables, "alembic_version"]
        self.columns = {
            name: [c.name for c in Base.metadata.tables[f"nexus.{name}"].columns] for name in tables
        }
        held = revision >= "0023"
        job = "document_embedding_job"
        if job in self.columns and not held:
            self.columns[job] = [c for c in self.columns[job] if c not in NEW_0023_COLUMNS]
        states = "'pending','processing'" + (",'held'" if held else "")
        self.checks = [
            {"name": "ck_document_embedding_job_status", "sqltext": f"status IN ({states})"},
            *({"name": n, "sqltext": "x"} for n in (NEW_0023_CHECKS if held else ())),
        ]
        self.indexes = [
            {
                "name": "ux_document_embedding_job_one_active_per_target",
                "dialect_options": {"postgresql_where": f"status IN ({states})"},
            }
        ]
        if held:
            self.indexes.append({"name": "ix_document_embedding_job_provider_wide"})

    def get_schema_names(self) -> list[str]:
        return self.schemas

    def get_table_names(self, schema: str) -> list[str]:
        assert schema == "nexus"
        return self.tables

    def get_columns(self, table: str, schema: str) -> list[dict[str, str]]:
        return [{"name": name} for name in self.columns[table]]

    def get_check_constraints(self, table: str, schema: str) -> list[dict[str, str]]:
        return self.checks

    def get_indexes(self, table: str, schema: str) -> list[dict[str, Any]]:
        return self.indexes


class Result:
    def __init__(self, values: list[Any]) -> None:
        self.values = values

    def scalar_one(self) -> Any:
        assert len(self.values) == 1
        return self.values[0]

    def scalars(self) -> Result:
        return self

    def all(self) -> list[Any]:
        return self.values


class Transaction:
    def __init__(self, log: list[str]) -> None:
        self.log, self.is_active = log, True

    def rollback(self) -> None:
        self.log.append("ROLLBACK")
        self.is_active = False


class Connection:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def begin(self) -> Transaction:
        self.engine.log.append("BEGIN")
        return Transaction(self.engine.log)

    def execute(self, statement: Any, parameters: Any = None) -> Result:
        sql = " ".join(str(statement).split())
        self.engine.log.append(sql)
        if self.engine.fail_on and self.engine.fail_on in sql:
            raise RuntimeError(f"driver said {URL} {PASSWORD}")
        if "shobj_description" in sql:
            return Result([self.engine.marker])
        if "current_database" in sql:
            return Result([self.engine.database])
        if "alembic_version" in sql:
            return Result(self.engine.versions)
        return Result([None])

    def close(self) -> None:
        self.engine.log.append("CLOSE")


class Engine:
    def __init__(
        self,
        *,
        database: str = DATABASE,
        marker: str | None = MARKER,
        versions: tuple[str, ...] = ("0023",),
        fail_on: str | None = None,
        connect_fails: bool = False,
    ) -> None:
        self.database, self.marker, self.versions = database, marker, list(versions)
        self.fail_on, self.connect_fails = fail_on, connect_fails
        self.log: list[str] = []
        self.created: list[tuple[Any, dict[str, Any]]] = []
        self.disposed = False

    def factory(self, url: Any, **kwargs: Any) -> Engine:
        self.created.append((url, kwargs))
        return self

    def connect(self) -> Connection:
        if self.connect_fails:
            raise RuntimeError(f"could not connect to {URL} {PASSWORD}")
        return Connection(self)

    def dispose(self) -> None:
        self.disposed = True


class Sessions:
    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0

    def __call__(self, **_: Any) -> Sessions:
        self.opened += 1
        return self

    def close(self) -> None:
        self.closed += 1


def open_session(
    values: dict[str, str],
    engine: Engine,
    sessions: Sessions,
    inspector: Inspector | None = None,
) -> Iterator[Any]:
    chosen = inspector or Inspector()
    return guard.open_verified_session(
        values,
        engine_factory=engine.factory,
        inspector_factory=lambda _connection: chosen,
        session_factory=sessions,
    )


def refused(
    values: dict[str, str], engine: Engine | None = None, inspector: Inspector | None = None
) -> str:
    """Runs the guard, requires a refusal with no writable session and no
    secret in the message, and returns the message."""
    engine, sessions = engine or Engine(), Sessions()
    with pytest.raises(guard.GuardRefusal) as info:
        next(open_session(values, engine, sessions, inspector))
    message = str(info.value)
    assert sessions.opened == 0
    for secret in (PASSWORD, "s3cret", MARKER, "://", "tester"):
        assert secret not in message
    printed = "".join(traceback.format_exception(info.value))  # what a log would hold
    for secret in (PASSWORD, "s3cret", MARKER, "driver said"):
        assert secret not in printed
    for statement in engine.log:
        assert statement.split()[0] in {"BEGIN", "SET", "SELECT", "ROLLBACK", "CLOSE"}
    return message


def no_connection(values: dict[str, str]) -> str:
    engine = Engine()
    message = refused(values, engine)
    assert engine.created == [] and engine.log == []
    return message


# --- opt-in and configuration ------------------------------------------------------------------


@pytest.mark.parametrize("flag", [None, "", "0"])
def test_without_opt_in_the_tests_skip_and_nothing_is_built(flag: str | None) -> None:
    engine = Engine()
    with pytest.raises(guard.GuardSkip, match="NEXUS_ALLOW_EMBEDDING_DB_TESTS"):
        next(open_session(env(NEXUS_ALLOW_EMBEDDING_DB_TESTS=flag), engine, Sessions()))
    assert engine.created == []


@pytest.mark.parametrize("flag", ["true", "yes", "2", " 1"])
def test_an_unrecognised_opt_in_value_fails_instead_of_skipping(flag: str) -> None:
    no_connection(env(NEXUS_ALLOW_EMBEDDING_DB_TESTS=flag))


def test_opt_in_with_no_other_configuration_fails_and_names_what_is_missing() -> None:
    message = no_connection({"NEXUS_ALLOW_EMBEDDING_DB_TESTS": "1"})
    assert "NEXUS_EMBEDDING_TEST_DATABASE_URL" in message


@pytest.mark.parametrize("general", ["DATABASE_URL", "DIRECT_DATABASE_URL"])
def test_general_database_urls_are_never_a_fallback(general: str) -> None:
    message = no_connection(env(NEXUS_EMBEDDING_TEST_DATABASE_URL=None) | {general: URL})
    assert "NEXUS_EMBEDDING_TEST_DATABASE_URL" in message


@pytest.mark.parametrize(
    "missing",
    [
        "NEXUS_EMBEDDING_TEST_EXPECTED_HOST",
        "NEXUS_EMBEDDING_TEST_EXPECTED_DATABASE",
        "NEXUS_EMBEDDING_TEST_CONFIRM_DISPOSABLE",
        "NEXUS_EMBEDDING_TEST_MARKER",
    ],
)
@pytest.mark.parametrize("value", [None, "  "])
def test_every_setting_is_required(missing: str, value: str | None) -> None:
    assert missing in no_connection(env(**{missing: value}))


@pytest.mark.parametrize(
    "value", ["1", "yes", f"disposable:{HOST}", "disposable:db.other.supabase.co/postgres"]
)
def test_the_confirmation_must_name_the_exact_target(value: str) -> None:
    assert "CONFIRM_DISPOSABLE" in no_connection(env(NEXUS_EMBEDDING_TEST_CONFIRM_DISPOSABLE=value))


@pytest.mark.parametrize("value", ["nexus-disposable:short", "test", MARKER.split(":")[1]])
def test_a_weak_marker_is_rejected(value: str) -> None:
    assert "MARKER" in no_connection(env(NEXUS_EMBEDDING_TEST_MARKER=value))


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("NEXUS_EMBEDDING_TEST_EXPECTED_HOST", "db.other-ref.supabase.co"),
        ("NEXUS_EMBEDDING_TEST_EXPECTED_HOST", "supabase.co"),
        ("NEXUS_EMBEDDING_TEST_EXPECTED_DATABASE", "nexus_test"),
        ("NEXUS_EMBEDDING_TEST_EXPECTED_DATABASE", "Postgres"),
    ],
)
def test_a_host_or_database_mismatch_is_rejected(name: str, value: str) -> None:
    no_connection(env(**{name: value}))


@pytest.mark.parametrize(
    "url",
    [
        "not a url",
        "postgresql+psycopg://",
        f"postgresql://tester:pw@{HOST}:5432/postgres",
        f"postgresql+psycopg2://tester:pw@{HOST}:5432/postgres",
        "sqlite:///file.db",
        f"postgresql+psycopg://tester:pw@{HOST}/postgres",  # no port: PGPORT decides
        f"postgresql+psycopg://{HOST}:5432/postgres",  # no user
        f"postgresql+psycopg://tester:pw@{HOST}:5432",  # no database
        "postgresql+psycopg://tester:pw@:5432/postgres",  # host from the environment
        f"postgresql+psycopg://tester:pw@{HOST},db.prod.supabase.co:5432/postgres",
        f"postgresql+psycopg://tester:p@ss@{HOST}:5432/postgres",  # unencoded password
        f"postgresql+psycopg://tester:pw@{HOST}:5432/postgres?host=db.prod.supabase.co",
        f"postgresql+psycopg://tester:pw@{HOST}:5432/postgres?hostaddr=10.0.0.1",
        f"postgresql+psycopg://tester:pw@{HOST}:5432/postgres?dbname=other",
        f"postgresql+psycopg://tester:pw@{HOST}:5432/postgres?service=prod",
        f"postgresql+psycopg://tester:pw@{HOST}:5432/postgres?options=-csearch_path%3Dpublic",
        f"postgresql+psycopg://tester:pw@{HOST}:5432/postgres?sslmode=disable",
        f"postgresql+psycopg://tester:pw@{HOST}:5432/postgres",  # TLS not required
    ],
)
def test_malformed_unsupported_or_ambiguous_urls_are_rejected(url: str) -> None:
    no_connection(env(NEXUS_EMBEDDING_TEST_DATABASE_URL=url))


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("localhost", 5432),
        ("127.0.0.1", 5432),
        ("[::1]", 5432),
        ("0.0.0.0", 5432),
        ("aws-0-us-east-1.pooler.supabase.com", 5432),
        (HOST, 6543),
    ],
)
def test_loopback_and_pooled_targets_are_rejected(host: str, port: int) -> None:
    plain = host.strip("[]")
    values = env(
        NEXUS_EMBEDDING_TEST_DATABASE_URL=f"postgresql+psycopg://t:pw@{host}:{port}/postgres",
        NEXUS_EMBEDDING_TEST_EXPECTED_HOST=plain,
        NEXUS_EMBEDDING_TEST_CONFIRM_DISPOSABLE=f"disposable:{plain}/postgres",
    )
    no_connection(values)


@pytest.mark.parametrize("variable", ["PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS"])
def test_libpq_variables_that_could_redirect_the_connection_are_rejected(variable: str) -> None:
    assert variable in no_connection(env(**{variable: "x"}))


@pytest.mark.parametrize(
    "application",
    [
        {"DATABASE_URL": URL},
        {"DIRECT_DATABASE_URL": f"postgresql+psycopg://app:x@{HOST}:5432/postgres"},
        {
            "DATABASE_URL": "postgresql+psycopg://postgres.disposable-ref:x@"
            "aws-0-us-east-1.pooler.supabase.com:6543/postgres"
        },
        {"SUPABASE_URL": "https://disposable-ref.supabase.co"},
        {"DATABASE_URL": "unparseable"},
    ],
)
def test_a_target_the_application_also_uses_is_rejected(application: dict[str, str]) -> None:
    no_connection(env() | application)


def test_a_different_application_database_does_not_block_the_test_target() -> None:
    other = {"DATABASE_URL": "postgresql+psycopg://app:x@db.prod-ref.supabase.co:5432/postgres"}
    assert guard.load_config(env() | other).host == HOST


def test_an_encoded_password_and_a_differently_cased_host_are_accepted() -> None:
    config = guard.load_config(
        env(
            NEXUS_EMBEDDING_TEST_DATABASE_URL=URL.replace(HOST, "DB.Disposable-Ref.SUPABASE.co."),
        )
    )
    assert (config.host, config.database) == (HOST, DATABASE)
    assert config.url.password == PASSWORD
    for secret in (PASSWORD, "s3cret", MARKER, "tester"):
        assert secret not in repr(config)


def test_a_dotenv_file_is_never_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text(
        "\n".join(f"{k}={v}" for k, v in env().items()) + f"\nDATABASE_URL={URL}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    with pytest.raises(guard.GuardSkip):
        guard.load_config({})
    no_connection({"NEXUS_ALLOW_EMBEDDING_DB_TESTS": "1"})


# --- identity reported by the database ---------------------------------------------------------


@pytest.mark.parametrize(
    "engine",
    [
        Engine(database="production"),
        Engine(marker=None),
        Engine(marker="nexus-disposable:ffffffffffffffffffff"),
        Engine(marker=MARKER + " "),
        Engine(fail_on="current_database"),
        Engine(fail_on="shobj_description"),
        Engine(fail_on="READ ONLY"),
        Engine(connect_fails=True),
    ],
    ids=[
        "database",
        "no-marker",
        "other-marker",
        "padded-marker",
        "query",
        "comment",
        "read-only",
        "connect",
    ],
)
def test_an_identity_that_cannot_be_established_is_refused(engine: Engine) -> None:
    refused(env(), engine)
    assert not any("alembic_version" in s for s in engine.log)
    assert engine.disposed


# --- schema compatibility ----------------------------------------------------------------------


@pytest.mark.parametrize("revision", ["0020", "0021", "0022"])
def test_an_earlier_revision_is_refused(revision: str) -> None:
    engine = Engine(versions=(revision,))
    message = refused(env(), engine, Inspector(revision))
    assert "0023" in message


@pytest.mark.parametrize("versions", [(), ("0024",), ("9999",), ("0023", "0024")])
def test_an_unknown_future_or_ambiguous_revision_is_refused(versions: tuple[str, ...]) -> None:
    refused(env(), Engine(versions=versions))


def test_the_recorded_revision_alone_is_not_enough() -> None:
    message = refused(env(), Engine(versions=("0023",)), Inspector("0022"))
    assert "retry_not_before" in message


def test_the_structure_alone_is_not_enough() -> None:
    refused(env(), Engine(versions=("0022",)), Inspector("0023"))


@pytest.mark.parametrize("column", NEW_0023_COLUMNS)
def test_each_missing_0023_column_is_named(column: str) -> None:
    inspector = Inspector()
    inspector.columns["document_embedding_job"].remove(column)
    assert column in refused(env(), inspector=inspector)


@pytest.mark.parametrize("table", [*PARENT_TABLES, *NEW_TABLES, "alembic_version"])
def test_each_missing_table_is_refused(table: str) -> None:
    inspector = Inspector()
    inspector.tables.remove(table)
    assert table in refused(env(), inspector=inspector)


def test_a_missing_schema_is_refused() -> None:
    inspector = Inspector()
    inspector.schemas = ["public"]
    assert "nexus" in refused(env(), inspector=inspector)


@pytest.mark.parametrize("name", NEW_0023_CHECKS)
def test_each_missing_0023_constraint_is_named(name: str) -> None:
    inspector = Inspector()
    inspector.checks = [c for c in inspector.checks if c["name"] != name]
    assert name in refused(env(), inspector=inspector)


@pytest.mark.parametrize(
    "damage",
    ["status_without_held", "slot_without_held", "no_slot_index", "no_blocker_index"],
)
def test_0022_style_constraint_or_index_definitions_are_refused(damage: str) -> None:
    inspector = Inspector()
    old = Inspector("0022")
    if damage == "status_without_held":
        inspector.checks[0] = old.checks[0]
    elif damage == "slot_without_held":
        inspector.indexes[0] = old.indexes[0]
    elif damage == "no_slot_index":
        del inspector.indexes[0]
    else:
        del inspector.indexes[1]
    refused(env(), inspector=inspector)


def test_a_failing_schema_inspection_is_refused_without_driver_text() -> None:
    class Broken(Inspector):
        def get_columns(self, table: str, schema: str) -> list[dict[str, str]]:
            raise RuntimeError(f"{URL} {PASSWORD}")

    assert "RuntimeError" in refused(env(), inspector=Broken())


# --- the compatible case -----------------------------------------------------------------------


def test_a_verified_target_is_checked_read_only_then_rolled_back() -> None:
    engine, sessions = Engine(), Sessions()
    generator = open_session(env(), engine, sessions)
    session = next(generator)

    assert session is sessions and sessions.opened == 1
    url, options = engine.created[0]
    assert (url.host, url.database) == (HOST, DATABASE)
    assert "search_path=nexus,public" in options["connect_args"]["options"]
    assert options["connect_args"]["prepare_threshold"] is None
    assert engine.log[:2] == ["BEGIN", "SET TRANSACTION READ ONLY"]
    # every check ran in the read-only transaction, which ended before the
    # test transaction began
    assert engine.log.index("ROLLBACK") > max(
        i for i, s in enumerate(engine.log) if s.startswith("SELECT")
    )
    assert engine.log[-1] == "BEGIN"

    with pytest.raises(StopIteration):
        next(generator)
    assert engine.log[-2:] == ["ROLLBACK", "CLOSE"]
    assert sessions.closed == 1 and engine.disposed


# --- the pytest fixture and collection path ----------------------------------------------------


def _fixture_function() -> Any:
    fixture: Any = guard.embedding_db_session
    return getattr(fixture, "__wrapped__", None) or fixture._get_wrapped_function()


def test_the_fixture_skips_when_not_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEXUS_ALLOW_EMBEDDING_DB_TESTS", raising=False)
    with pytest.raises(pytest.skip.Exception):
        next(_fixture_function()())


def test_the_fixture_fails_rather_than_skips_when_requested_but_unsafe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NEXUS_ALLOW_EMBEDDING_DB_TESTS", "1")
    monkeypatch.delenv("NEXUS_EMBEDDING_TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", URL)
    with pytest.raises(pytest.fail.Exception) as info:
        next(_fixture_function()())
    assert PASSWORD not in str(info.value) and "s3cret" not in str(info.value)


def test_the_fixture_does_not_use_the_shared_application_session() -> None:
    source = Path(guard.__file__).read_text(encoding="utf-8")
    assert "getfixturevalue" not in source and "get_settings" not in source


def test_the_root_conftest_does_not_import_the_application_at_load_time() -> None:
    """`app.main` builds an engine from `DATABASE_URL` as a side effect, and
    the root conftest is loaded for every test run, including these."""
    tree = ast.parse((Path(__file__).parents[1] / "conftest.py").read_text(encoding="utf-8"))
    imported = [
        node.module for node in tree.body if isinstance(node, ast.ImportFrom) and node.module
    ]
    assert not any(name in {"app.main", "app.db.session"} for name in imported)
