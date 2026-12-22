"""Provisioning, migration and command-line behaviour against a fake server.

No database is contacted. A pass shows the order of checks and refusals; it is
not evidence that any statement works on PostgreSQL."""

from __future__ import annotations

import ast
import io
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from alembic import command
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.environment import EnvironmentContext
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from tests import isolation
from tests.ci_database import migrate, provision, run, verify
from tests.ci_database.profile import CiProfile, load_profile
from tests.ci_database.verify import CiVerificationError
from tests.unit.ci_database_support import (
    BOOTSTRAP_PASSWORD,
    MARKER,
    MIGRATOR_PASSWORD,
    TESTER_PASSWORD,
    FakeServer,
    ci_environment,
)


def _profile(purpose: str) -> CiProfile:
    return load_profile(ci_environment(purpose), purpose=purpose, exists=lambda _: False)


# --- provisioning ----------------------------------------------------------------------------


def _pristine() -> tuple[CiProfile, FakeServer]:
    profile = _profile("provision")
    server = FakeServer(profile, database="postgres")
    server.extensions = []
    return profile, server


def test_an_untouched_server_from_this_run_is_accepted_without_writing() -> None:
    profile, server = _pristine()
    provision.verify_untouched_server(server, profile)
    assert server.writes() == []


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("database", "other"),
        ("user", "postgres"),
        ("cluster", "nexus-ci-" + "0" * 32),
        ("cluster", ""),
        ("cluster_source", "configuration file"),
        ("version", "180000"),
        ("age", 3600.0),
        ("databases", ["postgres", "template0", "template1", "app"]),
        ("databases", ["postgres", "template0", "template1", "nexus_ci_123456_1"]),
        ("roles", ["nexus_ci_bootstrap", "authenticator"]),
        ("extensions", [("vector", "0.8.0", "public")]),
        ("foreign_tables", 3),
        ("revision", "0020"),
    ],
)
def test_an_existing_or_unfamiliar_server_is_never_written_to(
    attribute: str, value: object
) -> None:
    profile, server = _pristine()
    provision.verify_untouched_server(server, profile)
    setattr(server, attribute, value)
    with pytest.raises(CiVerificationError):
        provision.verify_untouched_server(server, profile)
    assert server.writes() == []


def test_the_database_is_created_then_marked_and_roles_are_restricted() -> None:
    profile, server = _pristine()
    provision.create_database(server, profile)
    written = server.writes()
    assert written[0].startswith('CREATE DATABASE "nexus_ci_123456_1"')
    assert "IF NOT EXISTS" not in written[0]
    assert written[1].startswith("COMMENT ON DATABASE") and MARKER in written[1]
    roles = [s for s in written if s.startswith("CREATE ROLE")]
    assert len(roles) == 2
    assert all("NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT" in s for s in roles)
    assert not any("GRANT" in s and "CREATE" in s and "tester" in s for s in written)


def test_a_database_that_already_exists_is_never_marked() -> None:
    profile, server = _pristine()
    server.fail_on = "CREATE DATABASE"
    with pytest.raises(RuntimeError):
        provision.create_database(server, profile)
    assert [s.split()[0] for s in server.writes()] == ["CREATE"]


def test_extensions_go_to_public_and_the_bootstrap_password_is_removed() -> None:
    profile = _profile("provision")
    server = FakeServer(profile)
    server.extensions = []

    def execute(clause: Any, params: Any = None) -> Any:
        result = FakeServer.execute(server, clause, params)
        if str(clause).startswith("CREATE EXTENSION"):
            name = str(clause).split()[2]
            server.extensions.append((name, verify.EXTENSIONS[name][0], "public"))
        return result

    server_proxy = type("Proxy", (), {"execute": staticmethod(execute)})()
    provision.prepare_database(server_proxy, profile)
    assert "CREATE EXTENSION vector WITH SCHEMA public" in server.statements
    assert server.statements[-1] == "ALTER ROLE nexus_ci_bootstrap PASSWORD NULL"


@pytest.mark.parametrize("comment", [None, "nexus-disposable:" + "Z9" * 16])
def test_a_missing_or_reused_marker_stops_before_any_write(comment: str | None) -> None:
    profile = _profile("provision")
    server = FakeServer(profile)
    server.comment = comment
    with pytest.raises(CiVerificationError, match="marker"):
        provision.prepare_database(server, profile)
    assert server.writes() == []


def test_nothing_in_the_tooling_can_drop_reset_or_re_mark() -> None:
    sources = "".join(
        p.read_text(encoding="utf-8") for p in migrate.ENVIRONMENT.parent.rglob("*.py")
    )
    for forbidden in ("DROP ", "TRUNCATE", "ALTER SYSTEM", "SET cluster_name"):
        assert forbidden not in sources
    for path in migrate.ENVIRONMENT.parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                assert "subprocess" not in names, path.name
    assert sources.count("COMMENT ON DATABASE") == 1


# --- roles and grants ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "excess",
    [
        "OWNS",
        "nexus:CREATE",
        "public:CREATE",
        "database:CREATE",
        "alembic_version:UPDATE",
    ],
)
def test_a_test_role_with_extra_privilege_is_rejected(excess: str) -> None:
    server = FakeServer(_profile("verify"))
    verify.verify_tester_grants(server, "0020")
    server.tester_can = {excess}
    with pytest.raises(CiVerificationError):
        verify.verify_tester_grants(server, "0020")


@pytest.mark.parametrize("attribute", ["role_attributes", "memberships"])
def test_an_elevated_role_is_rejected(attribute: str) -> None:
    profile = _profile("verify")
    server = FakeServer(profile)
    verify.verify_target(server, profile)
    value: object = (True, False, False, False, False) if attribute == "role_attributes" else 1
    setattr(server, attribute, value)
    with pytest.raises(CiVerificationError):
        verify.verify_target(server, profile)


def test_a_privileged_account_cannot_stand_in_for_the_test_role() -> None:
    profile = _profile("verify")
    server = FakeServer(profile)
    server.user = "nexus_ci_bootstrap"
    with pytest.raises(CiVerificationError, match="role"):
        verify.verify_target(server, profile)


def test_another_database_owner_is_rejected() -> None:
    profile = _profile("verify")
    server = FakeServer(profile)
    server.owner = "nexus_ci_tester"
    with pytest.raises(CiVerificationError, match="owner"):
        verify.verify_target(server, profile)


# --- migration graph and stages ---------------------------------------------------------------


def test_the_reviewed_graph_is_one_chain_and_the_released_head_is_unchanged() -> None:
    migrate.verify_graph()
    released = Config()
    released.set_main_option("script_location", str(migrate.BACKEND / "alembic"))
    assert ScriptDirectory.from_config(released).get_heads() == ["0020"]


@pytest.mark.parametrize(
    ("directory", "name", "revision", "down"),
    [
        ("drafts", "0024_extra.py", "0024", "0023"),
        ("drafts", "0021_second_head.py", "9999", "0020"),
        ("versions", "0021_promoted.py", "0021", "0020"),
    ],
)
def test_an_unreviewed_migration_file_stops_the_graph_check(
    tmp_path: Path, directory: str, name: str, revision: str, down: str
) -> None:
    for folder in ("versions", "drafts"):
        shutil.copytree(
            migrate.BACKEND / "alembic" / folder,
            tmp_path / "alembic" / folder,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    migrate.verify_graph(tmp_path)
    (tmp_path / "alembic" / directory / name).write_text(
        f"revision = {revision!r}\ndown_revision = {down!r}\n", encoding="utf-8"
    )
    with pytest.raises(CiVerificationError):
        migrate.verify_graph(tmp_path)


def test_expected_tables_match_the_ddl_the_migrations_render() -> None:
    """Offline SQL rendering, so a wrong table list is found before any run."""
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer}
    )
    tables = {"alembic_version"}
    with Operations.context(context):
        for script in reversed(list(scripts.walk_revisions())):
            buffer.seek(0)
            buffer.truncate()
            script.module.upgrade()
            for line in buffer.getvalue().splitlines():
                words = line.replace("(", " ").split()
                if words[:2] == ["CREATE", "TABLE"]:
                    tables.add(words[2].removeprefix("nexus."))
                elif words[:2] == ["DROP", "TABLE"]:
                    tables.discard(words[2].rstrip(";").removeprefix("nexus."))
            if script.revision >= "0020":
                assert tables == verify.expected_tables(script.revision), script.revision


class _Engine:
    def __init__(self, server: FakeServer) -> None:
        self.server = server
        self.connections = 0

    @contextmanager
    def connect(self) -> Iterator[Any]:
        self.connections += 1
        server = self.server

        class Connection:
            execute = staticmethod(server.execute)

            @staticmethod
            @contextmanager
            def begin() -> Iterator[None]:
                yield

        self.connection = Connection()
        yield self.connection


def _stage(stage: str, server: FakeServer, profile: CiProfile) -> list[str]:
    applied: list[str] = []
    engine = _Engine(server)

    def upgrade(config: Config, target: str) -> None:
        assert config.attributes["connection"] is engine.connection  # the verified one
        applied.append(target)
        server.revision = target

    migrate.run_stage(engine, profile, stage, upgrade=upgrade)
    assert engine.connections == 1
    return applied


@pytest.mark.parametrize(
    ("stage", "before", "after"),
    [("released", None, "0020"), ("0021", "0020", "0021"), ("0022", "0021", "0022")],
)
def test_a_stage_applies_one_fixed_target_then_grants(
    stage: str, before: str | None, after: str
) -> None:
    profile = _profile("migrate")
    server = FakeServer(profile)
    server.revision = before
    assert _stage(stage, server, profile) == [after]
    assert server.writes() == list(migrate.GRANTS)


@pytest.mark.parametrize(
    ("stage", "revision"),
    [("released", "0020"), ("0021", None), ("0021", "0021"), ("0023", "0021")],
)
def test_an_unexpected_starting_revision_applies_nothing(stage: str, revision: str | None) -> None:
    profile = _profile("migrate")
    server = FakeServer(profile)
    server.revision = revision
    with pytest.raises(CiVerificationError):
        _stage(stage, server, profile)
    assert server.writes() == []


def test_unexpected_objects_apply_nothing() -> None:
    profile = _profile("migrate")
    server = FakeServer(profile)
    server.revision = "0020"
    server.extra_tables = {"someone_elses"}
    with pytest.raises(CiVerificationError, match="tables"):
        _stage("0021", server, profile)
    assert server.writes() == []


@pytest.mark.parametrize("stage", ["head", "heads", "0024", "base", "-1"])
def test_there_is_no_free_form_migration_target(stage: str) -> None:
    profile = _profile("migrate")
    with pytest.raises(CiVerificationError, match="stage"):
        migrate.run_stage(object(), profile, stage)


def test_migrations_need_the_migration_profile() -> None:
    with pytest.raises(CiVerificationError, match="profile"):
        migrate.run_stage(object(), _profile("provision"), "released")


# --- the test-only Alembic environment --------------------------------------------------------


def test_the_environment_imports_no_application_configuration() -> None:
    tree = ast.parse((migrate.ENVIRONMENT / "env.py").read_text(encoding="utf-8"))
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    } | {a.name for node in ast.walk(tree) if isinstance(node, ast.Import) for a in node.names}
    assert imported == {"sqlalchemy", "alembic"}


def test_the_environment_refuses_to_run_without_a_verified_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DIRECT_DATABASE_URL", "postgresql+psycopg://u:p@db.example.com/x")
    with pytest.raises(RuntimeError, match="guarded"):
        command.upgrade(migrate.alembic_config(), "0020")


def test_the_environment_uses_only_the_supplied_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DIRECT_DATABASE_URL", "postgresql+psycopg://u:p@db.example.com/x")
    seen: dict[str, Any] = {}

    @contextmanager
    def transaction(self: Any) -> Iterator[None]:
        yield

    monkeypatch.setattr(EnvironmentContext, "configure", lambda self, **kw: seen.update(kw))
    monkeypatch.setattr(EnvironmentContext, "begin_transaction", transaction)
    monkeypatch.setattr(EnvironmentContext, "run_migrations", lambda self: None)
    connection = type("C", (), {"execute": lambda *a: None, "commit": lambda *a: None})()
    config = migrate.alembic_config()
    config.attributes["connection"] = connection
    command.upgrade(config, "0020")
    assert seen["connection"] is connection and "url" not in seen
    assert seen["version_table_schema"] == "nexus"


# --- command line ----------------------------------------------------------------------------


def _no_engine(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("no engine may be built after a refusal")


@pytest.mark.parametrize("arguments", [["provision"], ["migrate", "released"], ["verify"]])
def test_outside_the_workflow_the_command_refuses_before_building_an_engine(
    arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert run.main(arguments, engine_factory=_no_engine, env={}) == 2
    assert "refused" in capsys.readouterr().err
    assert isolation.take_violations() == []


def test_a_driver_error_is_reported_without_statement_or_password(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "load_profile", lambda env, purpose: _profile(purpose))

    def explode(*args: Any, **kwargs: Any) -> Any:
        raise ValueError(f"CREATE ROLE x PASSWORD '{MIGRATOR_PASSWORD}' at 127.0.0.1")

    assert run.main(["provision"], engine_factory=explode, env={}) == 1
    output = capsys.readouterr()
    for secret in (BOOTSTRAP_PASSWORD, MIGRATOR_PASSWORD, TESTER_PASSWORD, MARKER, "CREATE ROLE"):
        assert secret not in output.out + output.err
    assert "ValueError" in output.err


def test_the_driver_guard_blocks_the_ci_target_outside_the_runner() -> None:
    """Importing the profile opens nothing for the rest of the test process."""
    url = _profile("verify").url()
    kwargs = {"host": url.host, "port": url.port, "dbname": url.database, "user": url.username}
    with pytest.raises(isolation.LiveAccessBlocked):
        isolation.check_database_connection("", kwargs)
    isolation.take_violations()


@pytest.mark.parametrize("purpose", ["provision", "migrate", "verify"])
def test_the_driver_receives_exactly_the_validated_target(purpose: str) -> None:
    url = _profile(purpose).url()
    engine = create_engine(url)  # builds arguments only; never connects
    _, arguments = engine.dialect.create_connect_args(engine.url)
    assert not {"hostaddr", "service", "options"} & set(arguments)
    with isolation.permitted_database(url):
        isolation.check_database_connection("", arguments)
    assert isolation.take_violations() == []


def test_literals_in_provisioning_statements_are_not_read_as_parameters() -> None:
    profile, server = _pristine()
    provision.create_database(server, profile)
    for statement in server.writes():
        assert text(statement).compile().params == {}, statement.split()[:2]
