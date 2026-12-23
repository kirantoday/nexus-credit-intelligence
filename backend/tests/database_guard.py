"""The general (non-embedding) database test contract.

Same safety checks as the embedding guard, under its own settings, so that
authorizing one never authorizes the other:

    NEXUS_ALLOW_DB_TESTS           1
    NEXUS_TEST_DATABASE_URL        postgresql+psycopg://USER:PASSWORD@HOST:5432/DB?sslmode=require
    NEXUS_TEST_EXPECTED_HOST       HOST
    NEXUS_TEST_EXPECTED_DATABASE   DB
    NEXUS_TEST_CONFIRM_DISPOSABLE  disposable:HOST/DB
    NEXUS_TEST_DATABASE_MARKER     nexus-disposable:<16+ random characters>

The schema requirement is only that of the released migrations; the embedding
revision 0023 is not required here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.db.base import NEXUS_SCHEMA
from tests.integration import embedding_db_guard as base

GENERAL_NAMES = base.GuardNames(
    opt_in="NEXUS_ALLOW_DB_TESTS",
    url="NEXUS_TEST_DATABASE_URL",
    host="NEXUS_TEST_EXPECTED_HOST",
    database="NEXUS_TEST_EXPECTED_DATABASE",
    confirm="NEXUS_TEST_CONFIRM_DISPOSABLE",
    marker="NEXUS_TEST_DATABASE_MARKER",
)
# The released head, plus the additive embedding drafts a disposable database
# may also carry. Anything else is refused until reviewed.
SUPPORTED_REVISIONS = frozenset({"0020", "0021", "0022", "0023"})
_REQUIRED_TABLES = (
    "alembic_version",
    "issuer",
    "provenance",
    "security",
    "research_document",
    "document_extraction",
    "document_chunk",
    "audit_event",
)


def verify_general_schema(
    connection: Any, *, inspector_factory: Callable[[Any], Any] = inspect
) -> None:
    """Read-only; never applies or repairs a migration."""
    try:
        inspector = inspector_factory(connection)
        problems: list[str] = []
        if NEXUS_SCHEMA not in inspector.get_schema_names():
            problems = [f"schema {NEXUS_SCHEMA} is missing"]
        else:
            tables = set(inspector.get_table_names(schema=NEXUS_SCHEMA))
            problems = [f"table {t} is missing" for t in _REQUIRED_TABLES if t not in tables]
        if not problems:
            versions = (
                connection.execute(text(f"SELECT version_num FROM {NEXUS_SCHEMA}.alembic_version"))
                .scalars()
                .all()
            )
            if len(versions) != 1 or versions[0] not in SUPPORTED_REVISIONS:
                problems = [f"recorded revision is not one of {sorted(SUPPORTED_REVISIONS)}"]
    except Exception as exc:  # noqa: BLE001 - only the type is safe to show
        raise base.GuardRefusal(
            f"the schema could not be inspected ({type(exc).__name__})"
        ) from None
    if problems:
        raise base.GuardRefusal("incompatible schema: " + "; ".join(problems))


def open_general_session(env: Mapping[str, str], **factories: Any) -> Iterator[Session]:
    return base.open_verified_session(
        env, names=GENERAL_NAMES, schema_check=verify_general_schema, **factories
    )
