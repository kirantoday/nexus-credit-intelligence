"""Read-only checks of the connected target. Nothing here writes, repairs or marks.

Two independent values must be found in the server itself:

- `cluster_name`, which PostgreSQL only reads at server start, carrying the nonce
  the workflow generated when it created the container; and
- the database comment, written by provisioning into the database it had just
  created.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from app.db.base import NEXUS_SCHEMA, Base
from tests.ci_database.profile import BOOTSTRAP_ROLE, TESTER_ROLE, CiProfile

# pgvector/pgvector:0.8.7-pg17 (ADR-022). Review the pinned image before each
# authorized run.
SERVER_VERSION_NUM = "170012"
EXTENSIONS = {"vector": ("0.8.7", "public"), "pg_trgm": ("1.6", "public")}

DRAFT_TABLES = {
    "0021": frozenset({"public_document_approval"}),
    "0022": frozenset({"document_embedding_job", "document_chunk_embedding", "embedding_call_log"}),
    "0023": frozenset(),
}

SERVER_SQL = (
    "SELECT current_database(), current_user, session_user, "
    "current_setting('cluster_name'), current_setting('server_version_num')"
)
CLUSTER_SOURCE_SQL = "SELECT source FROM pg_settings WHERE name = 'cluster_name'"
DATABASE_SQL = (
    "SELECT pg_get_userbyid(datdba), shobj_description(oid, 'pg_database') "
    "FROM pg_database WHERE datname = current_database()"
)
ROLE_SQL = (
    "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
    "FROM pg_roles WHERE rolname = current_user"
)
MEMBERSHIP_SQL = (
    "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
    "WHERE r.rolname = current_user"
)
EXTENSION_SQL = (
    "SELECT e.extname, e.extversion, n.nspname FROM pg_extension e "
    "JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname <> 'plpgsql'"
)
# `pg_` is reserved by PostgreSQL, so no user schema can hide behind it.
SCHEMAS_SQL = (
    "SELECT nspname FROM pg_namespace "
    "WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'"
)
TABLES_SQL = "SELECT tablename FROM pg_tables WHERE schemaname = :schema"
# Every kind of relation: tables, views, sequences, foreign tables and types.
FOREIGN_RELATIONS_SQL = (
    "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname !~ '^pg_' AND n.nspname NOT IN ('information_schema', :schema)"
)
REVISION_SQL = f"SELECT version_num FROM {NEXUS_SCHEMA}.alembic_version"  # noqa: S608
# Explicit casts: these functions are overloaded, so parameter types must be stated.
_ARGUMENTS = "CAST(:role AS name), CAST({} AS text), CAST(:privilege AS text)"
TABLE_PRIVILEGE_SQL = f"SELECT has_table_privilege({_ARGUMENTS.format(':relation')})"
SCHEMA_PRIVILEGE_SQL = f"SELECT has_schema_privilege({_ARGUMENTS.format(':schema')})"
DATABASE_PRIVILEGE_SQL = f"SELECT has_database_privilege({_ARGUMENTS.format('current_database()')})"
OWNED_SQL = (
    "SELECT (SELECT count(*) FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
    "WHERE r.rolname = :role) + (SELECT count(*) FROM pg_namespace n "
    "JOIN pg_roles r ON r.oid = n.nspowner WHERE r.rolname = :role)"
)


class CiVerificationError(Exception):
    """The connected target is not what this run created."""


def run(connection: Any, sql: str, **params: Any) -> Any:
    return connection.execute(text(sql), params)


def verify_server(connection: Any, profile: CiProfile, *, database: str) -> str:
    """Identity of the server, the database name and the connected role."""
    name, user, session_user, cluster, version = run(connection, SERVER_SQL).one()
    if name != database:
        raise CiVerificationError("the connected database is not the expected one")
    if user != profile.role or session_user != profile.role:
        raise CiVerificationError("the connected role is not the expected one")
    if cluster != profile.server_nonce:
        raise CiVerificationError("this server was not started by this run")
    if run(connection, CLUSTER_SOURCE_SQL).scalar() != "command line":
        raise CiVerificationError("the server nonce was not set when the server started")
    if version != SERVER_VERSION_NUM:
        raise CiVerificationError("unexpected PostgreSQL server version")
    return str(version)


def verify_target(connection: Any, profile: CiProfile) -> None:
    """The run's own database: server, marker, ownership and role limits."""
    verify_server(connection, profile, database=profile.database)
    owner, comment = run(connection, DATABASE_SQL).one()
    if owner != BOOTSTRAP_ROLE:
        raise CiVerificationError("unexpected database owner")
    if comment != profile.marker:
        raise CiVerificationError("the database does not carry this run's marker")
    if profile.role != BOOTSTRAP_ROLE:
        if any(run(connection, ROLE_SQL).one()):
            raise CiVerificationError("the connected role has elevated attributes")
        if run(connection, MEMBERSHIP_SQL).scalar() != 0:
            raise CiVerificationError("the connected role is a member of another role")


def verify_extensions(connection: Any) -> dict[str, tuple[str, str]]:
    found = {name: (version, schema) for name, version, schema in run(connection, EXTENSION_SQL)}
    if found != EXTENSIONS:
        raise CiVerificationError("extensions, versions or schemas are not the expected ones")
    return found


def released_tables() -> frozenset[str]:
    drafts = frozenset().union(*DRAFT_TABLES.values())
    mapped = {t.name for t in Base.metadata.tables.values() if t.schema == NEXUS_SCHEMA}
    return frozenset(mapped - drafts) | {"alembic_version"}


def expected_tables(revision: str) -> frozenset[str]:
    tables = released_tables()
    for draft, added in DRAFT_TABLES.items():
        if draft <= revision:
            tables |= added
    return tables


def verify_revision(connection: Any, revision: str | None) -> None:
    """`None` means nothing has been applied: no application schema at all."""
    schemas = {r[0] for r in run(connection, SCHEMAS_SQL)}
    if schemas != ({"public"} if revision is None else {"public", NEXUS_SCHEMA}):
        raise CiVerificationError("the schemas are not the expected ones")
    if run(connection, FOREIGN_RELATIONS_SQL, schema=NEXUS_SCHEMA).scalar() != 0:
        raise CiVerificationError("relations exist outside the application schema")
    if revision is None:
        return
    found = frozenset(r[0] for r in run(connection, TABLES_SQL, schema=NEXUS_SCHEMA))
    if found != expected_tables(revision):
        raise CiVerificationError(f"tables do not match revision {revision}")
    if [r[0] for r in run(connection, REVISION_SQL)] != [revision]:
        raise CiVerificationError(f"the recorded revision is not {revision}")


def verify_tester_grants(connection: Any, revision: str) -> None:
    """The restricted role can use the tables and can do nothing structural."""

    def may(sql: str, **params: Any) -> bool:
        return bool(run(connection, sql, role=TESTER_ROLE, **params).scalar())

    if not may(SCHEMA_PRIVILEGE_SQL, schema=NEXUS_SCHEMA, privilege="USAGE"):
        raise CiVerificationError("the test role cannot use the application schema")
    for schema in (NEXUS_SCHEMA, "public"):
        if may(SCHEMA_PRIVILEGE_SQL, schema=schema, privilege="CREATE"):
            raise CiVerificationError(f"the test role can create objects in {schema}")
    if may(DATABASE_PRIVILEGE_SQL, privilege="CREATE"):
        raise CiVerificationError("the test role can create schemas")
    if may(OWNED_SQL):
        raise CiVerificationError("the test role owns objects")
    for table in sorted(expected_tables(revision)):
        relation = f"{NEXUS_SCHEMA}.{table}"
        version_table = table == "alembic_version"
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            wanted = privilege == "SELECT" or not version_table
            if may(TABLE_PRIVILEGE_SQL, relation=relation, privilege=privilege) != wanted:
                raise CiVerificationError(f"unexpected {privilege} privilege on {table}")
