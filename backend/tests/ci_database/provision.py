"""Stage A: turns a server this job has just started into this run's database.

It cannot adopt an existing database. It first proves the whole server is
untouched and carries this run's start-up nonce; then it creates the database
with a plain `CREATE DATABASE`, which fails if the name exists, and only then
writes the marker. No function here marks, resets, repairs or drops anything.

Statements that carry a password are built from values the profile restricts to
letters and digits. Callers must never print a driver error: it quotes the SQL.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tests.ci_database import authentication, verify
from tests.ci_database.profile import (
    BOOTSTRAP_ROLE,
    MARKER_RE,
    MIGRATOR_ROLE,
    TESTER_ROLE,
    CiProfile,
)
from tests.ci_database.verify import CiVerificationError, run

MAINTENANCE_DATABASE = "postgres"
MAX_SERVER_AGE_SECONDS = 900

SERVER_AGE_SQL = "SELECT EXTRACT(EPOCH FROM clock_timestamp() - pg_postmaster_start_time())"
DATABASES_SQL = "SELECT datname FROM pg_database"
ROLES_SQL = "SELECT rolname FROM pg_roles WHERE rolname !~ '^pg_'"
# A new database's `public` holds nothing until an extension is created in it.
PUBLIC_OBJECTS_SQL = (
    "SELECT (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
    "WHERE n.nspname = 'public') + (SELECT count(*) FROM pg_type t "
    "JOIN pg_namespace n ON n.oid = t.typnamespace WHERE n.nspname = 'public')"
)
# Server-side evidence, readable only while the bootstrap role can still sign in.
HBA_SQL = "SELECT type, auth_method, coalesce(error, '') FROM pg_hba_file_rules"
_ROLE_OPTIONS = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS"


def _verify_empty(connection: Any) -> None:
    verify.verify_revision(connection, None)
    if run(connection, PUBLIC_OBJECTS_SQL).scalar() != 0:
        raise CiVerificationError("functions or types already exist in public")


def verify_untouched_server(connection: Any, profile: CiProfile) -> None:
    """Read-only, on the maintenance database."""
    verify.verify_server(connection, profile, database=MAINTENANCE_DATABASE)
    if float(run(connection, SERVER_AGE_SQL).scalar()) > MAX_SERVER_AGE_SECONDS:
        raise CiVerificationError("the server is not newly started")
    databases = {r[0] for r in run(connection, DATABASES_SQL)}
    if databases != {MAINTENANCE_DATABASE, "template0", "template1"}:
        raise CiVerificationError("the server already holds other databases")
    if {r[0] for r in run(connection, ROLES_SQL)} != {BOOTSTRAP_ROLE}:
        raise CiVerificationError("the server already holds other roles")
    if list(run(connection, verify.EXTENSION_SQL)):
        raise CiVerificationError("the server already has extensions installed")
    _verify_empty(connection)


def create_database(connection: Any, profile: CiProfile) -> None:
    """On the maintenance database, in autocommit. Any failure stops here."""
    if not MARKER_RE.fullmatch(profile.marker):
        raise CiVerificationError("malformed marker")
    name = profile.database
    run(connection, f'CREATE DATABASE "{name}" OWNER {BOOTSTRAP_ROLE}')
    run(connection, f"COMMENT ON DATABASE \"{name}\" IS '{profile.marker}'")
    for role in (MIGRATOR_ROLE, TESTER_ROLE):
        password = profile.passwords[role]
        if not password.isalnum():
            raise CiVerificationError("malformed password")
        run(connection, f"CREATE ROLE {role} {_ROLE_OPTIONS} PASSWORD '{password}'")
    for existing in (MAINTENANCE_DATABASE, "template1", name):
        run(connection, f'REVOKE ALL ON DATABASE "{existing}" FROM PUBLIC')
    run(connection, f'GRANT CONNECT, CREATE ON DATABASE "{name}" TO {MIGRATOR_ROLE}')
    run(connection, f'GRANT CONNECT ON DATABASE "{name}" TO {TESTER_ROLE}')


def verify_host_authentication(connection: Any) -> None:
    """Every network rule must demand SCRAM. Socket rules are not reachable from
    another container and are not covered."""
    rules = [tuple(r) for r in run(connection, HBA_SQL)]
    network = [method for kind, method, _ in rules if kind.startswith("host")]
    if any(error for _, _, error in rules):
        raise CiVerificationError("the authentication configuration has errors")
    if not network or set(network) != {"scram-sha-256"}:
        raise CiVerificationError("a network rule does not require a password")


def prepare_database(
    connection: Any,
    profile: CiProfile,
    *,
    probing: Callable[..., str] = authentication.probe,
) -> None:
    """On the new database, in autocommit: extensions, then the bootstrap role
    loses its password, and signing in with the old one is shown to fail."""
    verify.verify_target(connection, profile)
    _verify_empty(connection)
    verify_host_authentication(connection)
    for name, (_, schema) in verify.EXTENSIONS.items():
        run(connection, f"CREATE EXTENSION {name} WITH SCHEMA {schema}")
    run(connection, "REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    verify.verify_extensions(connection)
    run(connection, f"ALTER ROLE {BOOTSTRAP_ROLE} PASSWORD NULL")
    url = profile.url()
    authentication.require_signed_in(probing, url, TESTER_ROLE, profile.passwords[TESTER_ROLE])
    authentication.require_refused(
        probing, url, BOOTSTRAP_ROLE, password=profile.passwords[BOOTSTRAP_ROLE]
    )
