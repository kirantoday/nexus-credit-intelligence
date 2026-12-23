"""The explicit safety profile for one disposable PostgreSQL on a GitHub-hosted runner.

It is separate from, and does not relax, the contracts in
`tests/database_guard.py` and `tests/integration/embedding_db_guard.py`, which
still refuse loopback and require TLS.

No connection URL is ever read. The target is built from fixed constants and the
run identity, so there is no URL to redirect, and any URL variable is refused.

**Limits.** Every value checked here is an environment variable, so all of it can
be forged by someone who sets out to. It stops accidents; it is not proof that a
database is disposable. That needs the server and database checks in `verify`.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.engine import URL

from tests import isolation

REPOSITORY = "kirantoday/nexus-credit-intelligence"
WORKFLOW_PATH = ".github/workflows/database-integration.yml"
# A run starts only from a branch named after the reviewed commit it is built on.
# The workflow checks that relationship; here only the shape is checked.
EVENT_NAME = "push"
REF_PREFIX = "refs/heads/ci-database/"
REF_RE = re.compile(REF_PREFIX + "[0-9a-f]{40}")

HOST = "127.0.0.1"
PORT = 55432
OPT_IN_ENV = "NEXUS_ALLOW_EPHEMERAL_CI_DB"

BOOTSTRAP_ROLE = "nexus_ci_bootstrap"
MIGRATOR_ROLE = "nexus_ci_migrator"
TESTER_ROLE = "nexus_ci_tester"
ROLES = {
    "provision": BOOTSTRAP_ROLE,
    "migrate": MIGRATOR_ROLE,
    "retire": MIGRATOR_ROLE,
    "verify": TESTER_ROLE,
}
PASSWORD_ENV = {
    BOOTSTRAP_ROLE: "NEXUS_CI_BOOTSTRAP_PASSWORD",
    MIGRATOR_ROLE: "NEXUS_CI_MIGRATOR_PASSWORD",
    TESTER_ROLE: "NEXUS_CI_TESTER_PASSWORD",
}

MARKER_RE = re.compile(r"nexus-disposable:[A-Za-z0-9]{32}")
NONCE_RE = re.compile(r"nexus-ci-[0-9a-f]{32}")
_PASSWORD_RE = re.compile(r"[A-Za-z0-9]{32,128}")
_NUMBER_RE = re.compile(r"[1-9][0-9]{0,19}")

_FORBIDDEN = frozenset(
    {
        *isolation.APPLICATION_VARIABLES,
        # Connection strings of every kind.
        "NEXUS_CI_DB_URL",
        "NEXUS_CI_DATABASE_URL",
        "NEXUS_TEST_DATABASE_URL",
        "NEXUS_EMBEDDING_TEST_DATABASE_URL",
        # libpq reads these even when the connection names a host.
        "PGHOST",
        "PGHOSTADDR",
        "PGPORT",
        "PGDATABASE",
        "PGUSER",
        "PGPASSWORD",
        "PGPASSFILE",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGSYSCONFDIR",
        "PGOPTIONS",
        "PGSSLMODE",
        "PGTARGETSESSIONATTRS",
        "PGLOADBALANCEHOSTS",
        # Other test contracts and live providers are never combined with this one.
        "NEXUS_ALLOW_DB_TESTS",
        "NEXUS_ALLOW_EMBEDDING_DB_TESTS",
        isolation.LIVE_PROVIDERS_ENV,
        "NEXUS_TEST_FRED_API_KEY",
        "NEXUS_TEST_OPENFIGI_API_KEY",
        "NEXUS_TEST_COURTLISTENER_API_TOKEN",
        "NEXUS_TEST_ANTHROPIC_API_KEY",
        "EMBEDDINGS_ENABLED",
    }
)


class CiProfileRefusal(Exception):
    """The environment is not demonstrably the disposable CI run. Messages name
    settings, never values."""


@dataclass(frozen=True)
class CiProfile:
    purpose: str
    role: str
    database: str
    run_id: str
    run_attempt: str
    marker: str = field(repr=False)
    server_nonce: str = field(repr=False)
    passwords: Mapping[str, str] = field(repr=False)

    def url(self, database: str | None = None) -> URL:
        """The only target this profile can name. `sslmode=disable` exists here
        and nowhere else: the traffic never leaves the runner's loopback."""
        return URL.create(
            "postgresql+psycopg",
            username=self.role,
            password=self.passwords[self.role],
            host=HOST,
            port=PORT,
            database=database or self.database,
            query={"sslmode": "disable"},
        )


def database_name(run_id: str, run_attempt: str) -> str:
    return f"nexus_ci_{run_id}_{run_attempt}"


def _equal(env: Mapping[str, str], name: str, expected: str) -> None:
    if env.get(name) != expected:
        raise CiProfileRefusal(f"{name} is missing or is not the required value")


def _matching(env: Mapping[str, str], name: str, pattern: re.Pattern[str]) -> str:
    value = env.get(name, "")
    if not pattern.fullmatch(value):
        raise CiProfileRefusal(f"{name} is missing or malformed")
    return value


def _env_files() -> tuple[Path, ...]:
    backend = Path(__file__).resolve().parents[2]
    return (backend / ".env", backend.parent / ".env", Path.cwd() / ".env")


def load_profile(
    env: Mapping[str, str] | None = None,
    *,
    purpose: str,
    exists: Callable[[Path], bool] = Path.exists,
) -> CiProfile:
    """Validates the environment only; builds no engine and opens nothing."""
    env = dict(os.environ) if env is None else env
    if purpose not in ROLES:
        raise CiProfileRefusal("unknown purpose")

    _equal(env, OPT_IN_ENV, "1")
    _equal(env, "CI", "true")
    _equal(env, "GITHUB_ACTIONS", "true")
    _equal(env, "RUNNER_ENVIRONMENT", "github-hosted")
    _equal(env, "RUNNER_OS", "Linux")
    _equal(env, "GITHUB_REPOSITORY", REPOSITORY)
    _equal(env, "GITHUB_EVENT_NAME", EVENT_NAME)
    ref = env.get("GITHUB_REF", "")
    if not REF_RE.fullmatch(ref):
        raise CiProfileRefusal(f"GITHUB_REF must be {REF_PREFIX}<reviewed 40-character commit>")
    _equal(env, "GITHUB_WORKFLOW_REF", f"{REPOSITORY}/{WORKFLOW_PATH}@{ref}")
    run_id = _matching(env, "GITHUB_RUN_ID", _NUMBER_RE)
    # A re-run would repeat an approval that was given once.
    _equal(env, "GITHUB_RUN_ATTEMPT", "1")
    run_attempt = "1"

    present = sorted(n for n, v in env.items() if n.upper() in _FORBIDDEN and v.strip())
    if present:
        raise CiProfileRefusal(f"these must not be set: {', '.join(present)}")
    if any(exists(path) for path in _env_files()):
        raise CiProfileRefusal("a .env file is present; remove it from the checkout")

    database = database_name(run_id, run_attempt)
    _equal(env, "NEXUS_CI_DB_HOST", HOST)
    _equal(env, "NEXUS_CI_DB_PORT", str(PORT))
    _equal(env, "NEXUS_CI_DB_NAME", database)
    _equal(env, "NEXUS_CI_DB_CONFIRM", f"ephemeral:{HOST}:{PORT}/{database}")
    marker = _matching(env, "NEXUS_CI_DB_MARKER", MARKER_RE)
    nonce = _matching(env, "NEXUS_CI_SERVER_NONCE", NONCE_RE)
    if marker.rsplit(":", 1)[1] == nonce.rsplit("-", 1)[1]:
        raise CiProfileRefusal("the database marker and the server nonce must be independent")

    role = ROLES[purpose]
    # Provisioning creates the other two roles, so it alone sees every password.
    wanted = tuple(PASSWORD_ENV) if purpose == "provision" else (role,)
    for other, name in PASSWORD_ENV.items():
        if other not in wanted and env.get(name, "").strip():
            raise CiProfileRefusal(f"{name} must not be available to the {purpose} step")
    passwords = {r: _matching(env, PASSWORD_ENV[r], _PASSWORD_RE) for r in wanted}
    if len(set(passwords.values())) != len(passwords):
        raise CiProfileRefusal("each role needs its own password")

    return CiProfile(
        purpose=purpose,
        role=role,
        database=database,
        run_id=run_id,
        run_attempt=run_attempt,
        marker=marker,
        server_nonce=nonce,
        passwords=passwords,
    )
