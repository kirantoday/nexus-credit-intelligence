"""Fakes for the CI database tooling tests. Nothing here opens a connection: the
fake server answers the tooling's own read-only queries from a dictionary and
records every statement, so a test can show that nothing was written."""

from __future__ import annotations

from typing import Any

from tests.ci_database import authentication, provision, verify
from tests.ci_database.profile import BOOTSTRAP_ROLE, TESTER_ROLE, CiProfile

MARKER = "nexus-disposable:" + "A1" * 16
NONCE = "nexus-ci-" + "b2" * 16
BOOTSTRAP_PASSWORD = "bootstrap" + "0" * 32
MIGRATOR_PASSWORD = "migrator" + "1" * 32
TESTER_PASSWORD = "tester" + "2" * 32
DATABASE = "nexus_ci_123456_1"
REF = "refs/heads/ci-database/" + "c3" * 20
REPOSITORY = "kirantoday/nexus-credit-intelligence"


def ci_environment(purpose: str = "migrate", /, **changes: str | None) -> dict[str, str]:
    passwords = {
        "NEXUS_CI_BOOTSTRAP_PASSWORD": BOOTSTRAP_PASSWORD,
        "NEXUS_CI_MIGRATOR_PASSWORD": MIGRATOR_PASSWORD,
        "NEXUS_CI_TESTER_PASSWORD": TESTER_PASSWORD,
    }
    own = {"migrate": "NEXUS_CI_MIGRATOR_PASSWORD", "verify": "NEXUS_CI_TESTER_PASSWORD"}
    env = {
        "NEXUS_ALLOW_EPHEMERAL_CI_DB": "1",
        "CI": "true",
        "GITHUB_ACTIONS": "true",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "Linux",
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": REF,
        "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/.github/workflows/database-integration.yml@{REF}",
        "GITHUB_RUN_ID": "123456",
        "GITHUB_RUN_ATTEMPT": "1",
        "NEXUS_CI_DB_HOST": "127.0.0.1",
        "NEXUS_CI_DB_PORT": "55432",
        "NEXUS_CI_DB_NAME": DATABASE,
        "NEXUS_CI_DB_CONFIRM": f"ephemeral:127.0.0.1:55432/{DATABASE}",
        "NEXUS_CI_DB_MARKER": MARKER,
        "NEXUS_CI_SERVER_NONCE": NONCE,
        **(passwords if purpose == "provision" else {own[purpose]: passwords[own[purpose]]}),
    }
    for name, value in changes.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


class FakeAuthentication:
    """A server's sign-in behaviour: SCRAM by default, `trust` to show that a
    permissive server is caught, `down` for one that cannot be reached."""

    def __init__(self) -> None:
        self.passwords: dict[str, str | None] = {
            BOOTSTRAP_ROLE: BOOTSTRAP_PASSWORD,
            "nexus_ci_migrator": MIGRATOR_PASSWORD,
            TESTER_ROLE: TESTER_PASSWORD,
        }
        self.method = "scram"
        self.down = False
        self.attempts: list[tuple[str, bool]] = []

    def __call__(
        self, url: Any, *, role: str, password: str | None, require_scram: bool = False
    ) -> str:
        self.attempts.append((role, password is not None))
        if self.down:
            return authentication.UNAVAILABLE
        if self.method == "trust":
            return authentication.UNAVAILABLE if require_scram else authentication.CONNECTED
        if password is None:
            return authentication.PASSWORD_REQUIRED
        if password == self.passwords[role]:
            return authentication.CONNECTED
        return authentication.PASSWORD_REJECTED

    def observe(self, sql: str) -> None:
        if sql.startswith("ALTER ROLE") and sql.endswith("PASSWORD NULL"):
            self.passwords[sql.split()[2]] = None


class Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    def __iter__(self) -> Any:
        return iter(self.rows)

    def one(self) -> tuple[Any, ...]:
        assert len(self.rows) == 1
        return self.rows[0]

    def scalar(self) -> Any:
        return self.rows[0][0] if self.rows else None

    def scalars(self) -> Result:
        return Result([row[0] for row in self.rows])

    def all(self) -> list[Any]:
        return self.rows


class CatalogResult(Result):
    """The preflight's catalog double answers with plain values and objects."""

    def scalar(self) -> Any:
        return self.rows[0] if self.rows else None


class FakeServer:
    """One connection's view of a server. Change an attribute to break a check."""

    def __init__(self, profile: CiProfile, *, database: str | None = None) -> None:
        self.database = database or profile.database
        self.user = self.session_user = profile.role
        self.cluster = profile.server_nonce
        self.cluster_source = "command line"
        self.version = verify.SERVER_VERSION_NUM
        self.owner = BOOTSTRAP_ROLE
        self.comment: str | None = profile.marker
        self.role_attributes = (False,) * 5
        self.memberships = 0
        self.extensions = [("vector", "0.8.7", "public"), ("pg_trgm", "1.6", "public")]
        self.age = 5.0
        self.databases = ["postgres", "template0", "template1"]
        self.roles = [BOOTSTRAP_ROLE]
        self.foreign_relations = 0
        self.extra_schemas: set[str] = set()
        self.public_objects = 0
        # Answers the worker preflight's catalog queries, when a test sets one.
        self.catalog: Any = None
        self.authentication: FakeAuthentication | None = None
        self.hba = [("local", "trust", ""), ("host", "scram-sha-256", "")]
        self.login_roles = [BOOTSTRAP_ROLE, "nexus_ci_migrator", TESTER_ROLE]
        self.assumable: list[str] = []
        self.revision: str | None = None
        self.extra_tables: set[str] = set()
        self.tester_can: set[str] = set()
        self.statements: list[str] = []
        self.fail_on: str | None = None

    def writes(self) -> list[str]:
        reads = ("SELECT", "SET TRANSACTION READ ONLY")
        return [s for s in self.statements if not s.lstrip().startswith(reads)]

    def execute(self, clause: Any, params: dict[str, Any] | None = None) -> Result:
        sql, params = str(clause), params or {}
        self.statements.append(sql)
        if self.authentication is not None:
            self.authentication.observe(sql)
        if self.fail_on and sql.startswith(self.fail_on):
            raise RuntimeError("injected failure")
        if self.catalog is not None and "pg_catalog." in sql:
            return CatalogResult(self.catalog.answer(sql, params))
        schemas = {"public"} | ({"nexus"} if self.revision else set()) | self.extra_schemas
        tables = (
            verify.expected_tables(self.revision) | self.extra_tables if self.revision else set()
        )
        answers: dict[str, list[tuple[Any, ...]]] = {
            verify.SERVER_SQL: [
                (self.database, self.user, self.session_user, self.cluster, self.version)
            ],
            verify.CLUSTER_SOURCE_SQL: [(self.cluster_source,)],
            verify.DATABASE_SQL: [(self.owner, self.comment)],
            verify.ROLE_SQL: [self.role_attributes],
            verify.MEMBERSHIP_SQL: [(self.memberships,)],
            verify.EXTENSION_SQL: list(self.extensions),
            verify.FOREIGN_RELATIONS_SQL: [(self.foreign_relations,)],
            verify.SCHEMAS_SQL: [(name,) for name in schemas],
            provision.PUBLIC_OBJECTS_SQL: [(self.public_objects,)],
            verify.TABLES_SQL: [(t,) for t in tables],
            verify.REVISION_SQL: [(self.revision,)],
            provision.SERVER_AGE_SQL: [(self.age,)],
            provision.HBA_SQL: list(self.hba),
            authentication.LOGIN_ROLES_SQL: [(r,) for r in self.login_roles],
            authentication.ASSUMABLE_ROLES_SQL: [(r,) for r in self.assumable],
            provision.DATABASES_SQL: [(d,) for d in self.databases],
            provision.ROLES_SQL: [(r,) for r in self.roles],
        }
        if sql == verify.OWNED_SQL:
            return Result([(1 if "OWNS" in self.tester_can else 0,)])
        if sql in (verify.SCHEMA_PRIVILEGE_SQL, verify.DATABASE_PRIVILEGE_SQL):
            assert params["role"] == TESTER_ROLE
            key = f"{params.get('schema', 'database')}:{params['privilege']}"
            return Result([(params["privilege"] == "USAGE" or key in self.tester_can,)])
        if sql == verify.TABLE_PRIVILEGE_SQL:
            table = params["relation"].split(".", 1)[1]
            allowed = params["privilege"] == "SELECT" or table != "alembic_version"
            return Result([(allowed or f"{table}:{params['privilege']}" in self.tester_can,)])
        return Result(answers.get(sql, []))
