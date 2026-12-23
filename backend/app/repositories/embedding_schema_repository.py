"""Read-only check that the database can support the embedding worker
(Milestone 10D.2, Phase 2A.2B).

The requirement is taken from the ORM models the worker actually queries, plus
the few constraints and indexes its correctness depends on. No migration
revision is compared: a later schema that still offers all of this passes, and
a matching revision with a missing object does not.

Constraint and predicate texts are compared after removing casts, parentheses
and spacing. That is not SQL equivalence: a differently written rule with the
same meaning is refused. Privileges are those the worker's own statements need;
row-level security, column grants and triggers are not examined.

Catalog `SELECT`s only: nothing is created, altered, granted or repaired. The
SQL has not been run against PostgreSQL; unit tests answer it from a double.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, NamedTuple

from sqlalchemy import Boolean, DateTime, Integer, Numeric, Text, Uuid, text
from sqlalchemy.orm import Session

from app.core.types import EmbeddingJobStatus
from app.db.base import NEXUS_SCHEMA
from app.db.vector_type import Vector
from app.models.audit import AuditEvent
from app.models.document_chunk import DocumentChunk
from app.models.document_chunk_embedding import DocumentChunkEmbedding
from app.models.document_embedding_job import DocumentEmbeddingJob
from app.models.document_extraction import DocumentExtraction
from app.models.embedding_call_log import EmbeddingCallLog
from app.models.provenance import Calculation, CalculationInput, Provenance
from app.models.public_document_approval import PublicDocumentApproval
from app.models.raw_provider_payload import RawProviderPayload
from app.models.research_document import ResearchDocument

# Column names and types are checked.
_EMBEDDING_MODELS = (
    DocumentEmbeddingJob,
    DocumentChunkEmbedding,
    EmbeddingCallLog,
    PublicDocumentApproval,
)
# Created by applied migrations: column names only.
_EXISTING_MODELS = (
    AuditEvent,
    Calculation,
    CalculationInput,
    DocumentChunk,
    DocumentExtraction,
    Provenance,
    RawProviderPayload,
    ResearchDocument,
)
_JOB_TABLE = DocumentEmbeddingJob.__tablename__


def _normalise(sql: str) -> str:
    """Lower case without casts, parentheses or spacing."""
    without_casts = re.sub(r"::(text|character varying)(\[\])?", "", sql.lower())
    return re.sub(r"[()\s]", "", without_casts)


def _status_in(prefix: str, normalised: str) -> set[str] | None:
    """The values of `<prefix>status IN (...)`, or `None` if it is not that."""
    literals = r"('[a-z_]+'(?:,'[a-z_]+')*)"
    found = re.fullmatch(rf"{prefix}status(?:=anyarray\[{literals}\]|in{literals})", normalised)
    if found is None:
        return None
    return set(re.findall(r"[a-z_]+", found.group(1) or found.group(2)))


def _allows_every_status(definition: str) -> bool:
    allowed = _status_in("check", definition)
    # A later revision may add states; every current one must remain.
    return allowed is not None and {status.value for status in EmbeddingJobStatus} <= allowed


# Constraint name -> does its normalised definition accept the worker's writes.
_REQUIRED_CHECKS: dict[str, Callable[[str], bool]] = {
    "ck_document_embedding_job_status": _allows_every_status,
    "ck_document_embedding_job_held_has_reason": (
        lambda d: d == "checkstatus<>'held'orhold_reasonisnotnull"
    ),
    "ck_document_embedding_job_delay_only_when_pending": (
        lambda d: d == "checkretry_not_beforeisnullorstatus='pending'"
    ),
    "ck_document_embedding_job_provider_wide_only_pending_or_held": (
        lambda d: _status_in("checknotprovider_wideor", d) == {"pending", "held"}
    ),
}


class _UniqueIndex(NamedTuple):
    table: str
    columns: frozenset[str]
    # Statuses of a partial index's `status IN (...)`; `None` for a full index.
    statuses: frozenset[str] | None


# The first backs `ON CONFLICT`, which needs a full unique index on exactly
# these columns in any order; the second keeps a held job's slot taken.
_REQUIRED_UNIQUE_INDEXES = {
    "ux_document_chunk_embedding_chunk_model": _UniqueIndex(
        DocumentChunkEmbedding.__tablename__,
        frozenset({"chunk_id", "embedding_model", "embedding_model_version"}),
        None,
    ),
    "ux_document_embedding_job_one_active_per_target": _UniqueIndex(
        _JOB_TABLE,
        frozenset({"document_extraction_id", "embedding_model", "embedding_model_version"}),
        frozenset({"pending", "processing", "held"}),
    ),
}

_READ, _ADD = ("SELECT",), ("SELECT", "INSERT")  # `INSERT ... RETURNING` also reads
# What the worker's statements do. It deletes nothing, and `FOR UPDATE` needs
# `UPDATE`.
_PRIVILEGES: dict[type[Any], tuple[str, ...]] = {
    DocumentEmbeddingJob: ("SELECT", "UPDATE"),
    DocumentChunkEmbedding: ("SELECT", "INSERT", "UPDATE"),
    EmbeddingCallLog: _ADD,
    AuditEvent: _ADD,
    Calculation: _ADD,
    CalculationInput: _ADD,
    Provenance: _ADD,
    PublicDocumentApproval: _READ,
    DocumentChunk: _READ,
    DocumentExtraction: _READ,
    RawProviderPayload: _READ,
    ResearchDocument: _READ,
}

_COLUMNS_SQL = text(
    """
    SELECT c.relname AS table_name, a.attname AS column_name,
           pg_catalog.format_type(a.atttypid, a.atttypmod) AS column_type
    FROM pg_catalog.pg_attribute a
    JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = :schema AND c.relname = ANY(:tables)
      AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
    """
)
_CHECKS_SQL = text(
    """
    SELECT con.conname AS name, pg_catalog.pg_get_constraintdef(con.oid) AS definition,
           con.convalidated AS validated
    FROM pg_catalog.pg_constraint con
    JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = :schema AND c.relname = :table AND con.contype = 'c'
    """
)
_INDEXES_SQL = text(
    """
    SELECT ic.relname AS name, c.relname AS table_name, i.indisunique AS is_unique,
           i.indisvalid AS is_valid, i.indisready AS is_ready,
           ARRAY(
               SELECT a.attname
               FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum, position)
               LEFT JOIN pg_catalog.pg_attribute a
                 ON a.attrelid = i.indrelid AND a.attnum = k.attnum
               WHERE k.position <= i.indnkeyatts
               ORDER BY k.position
           ) AS columns,
           pg_catalog.pg_get_expr(i.indpred, i.indrelid) AS predicate
    FROM pg_catalog.pg_index i
    JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
    JOIN pg_catalog.pg_class c ON c.oid = i.indrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = :schema AND c.relname = ANY(:tables)
    """
)
_SCHEMA_USAGE_SQL = text("SELECT pg_catalog.has_schema_privilege(CAST(:schema AS text), 'USAGE')")
_TABLE_PRIVILEGES_SQL = text(
    """
    SELECT r.table_name, r.privilege,
           pg_catalog.has_table_privilege(
               quote_ident(CAST(:schema AS text)) || '.' || quote_ident(r.table_name),
               r.privilege
           ) AS granted
    FROM unnest(CAST(:tables AS text[]), CAST(:privileges AS text[]))
         AS r(table_name, privilege)
    """
)
# The upsert casts to the unqualified type name, so it must resolve.
_VECTOR_TYPE_SQL = text("SELECT pg_catalog.to_regtype('vector') IS NOT NULL")


class SchemaProblem(NamedTuple):
    kind: str  # "missing", "permission" or "incompatible"
    name: str  # object name only: never a value from the database


def _expected_type(column_type: Any) -> str | None:
    if isinstance(column_type, Vector):
        return str(column_type.get_col_spec())
    if isinstance(column_type, Boolean):
        return "boolean"
    if isinstance(column_type, Integer):
        return "integer"
    if isinstance(column_type, Text):
        return "text"
    if isinstance(column_type, Uuid):
        return "uuid"
    if isinstance(column_type, DateTime) and column_type.timezone:
        return "timestamp with time zone"
    if isinstance(column_type, Numeric):
        return f"numeric({column_type.precision},{column_type.scale})"
    return None


def find_schema_problems(db: Session) -> list[SchemaProblem]:
    """Empty when every requirement is met. Database errors propagate."""
    models = (*_EMBEDDING_MODELS, *_EXISTING_MODELS)
    tables = [model.__tablename__ for model in models]
    found: dict[str, dict[str, str]] = {}
    for row in db.execute(_COLUMNS_SQL, {"schema": NEXUS_SCHEMA, "tables": tables}).all():
        found.setdefault(row.table_name, {})[row.column_name] = row.column_type

    problems: list[SchemaProblem] = []
    for model in models:
        table = model.__tablename__
        if table not in found:
            problems.append(SchemaProblem("missing", f"table {table}"))
            continue
        for column in model.__table__.columns:
            actual = found[table].get(column.name)
            if actual is None:
                problems.append(SchemaProblem("missing", f"column {table}.{column.name}"))
                continue
            expected = _expected_type(column.type) if model in _EMBEDDING_MODELS else None
            # An extension type may be reported schema-qualified.
            if expected is not None and actual.rsplit(".", 1)[-1] != expected:
                problems.append(SchemaProblem("incompatible", f"type of {table}.{column.name}"))

    checks = {
        row.name: row
        for row in db.execute(_CHECKS_SQL, {"schema": NEXUS_SCHEMA, "table": _JOB_TABLE}).all()
    }
    for name, accepts in _REQUIRED_CHECKS.items():
        check = checks.get(name)
        if check is None:
            problems.append(SchemaProblem("missing", f"constraint {name}"))
        elif not (check.validated and accepts(_normalise(check.definition))):
            problems.append(SchemaProblem("incompatible", f"constraint {name}"))

    indexes = {
        row.name: row
        for row in db.execute(_INDEXES_SQL, {"schema": NEXUS_SCHEMA, "tables": tables}).all()
    }
    for name, wanted in _REQUIRED_UNIQUE_INDEXES.items():
        index = indexes.get(name)
        if index is None:
            problems.append(SchemaProblem("missing", f"index {name}"))
        elif not _index_enforces(index, wanted):
            problems.append(SchemaProblem("incompatible", f"index {name}"))

    if not db.execute(_VECTOR_TYPE_SQL).scalar():
        problems.append(SchemaProblem("missing", "type vector on the search path"))
    if found:  # an absent schema has no privileges to ask about
        problems.extend(_privilege_problems(db, set(found)))
    return problems


def _index_enforces(index: Any, wanted: _UniqueIndex) -> bool:
    if not (index.is_unique and index.is_valid and index.is_ready):
        return False
    if index.table_name != wanted.table:
        return False
    columns = list(index.columns)
    if len(columns) != len(wanted.columns) or set(columns) != wanted.columns:
        return False
    if wanted.statuses is None:
        return index.predicate is None
    if index.predicate is None:
        return False
    return _status_in("", _normalise(index.predicate)) == wanted.statuses


def _privilege_problems(db: Session, present: set[str]) -> list[SchemaProblem]:
    if not db.execute(_SCHEMA_USAGE_SQL, {"schema": NEXUS_SCHEMA}).scalar():
        return [SchemaProblem("permission", f"USAGE on schema {NEXUS_SCHEMA}")]
    wanted = [
        (model.__tablename__, privilege)
        for model, privileges in _PRIVILEGES.items()
        if model.__tablename__ in present
        for privilege in privileges
    ]
    rows = db.execute(
        _TABLE_PRIVILEGES_SQL,
        {
            "schema": NEXUS_SCHEMA,
            "tables": [table for table, _ in wanted],
            "privileges": [privilege for _, privilege in wanted],
        },
    ).all()
    return [
        SchemaProblem("permission", f"{row.privilege} on {row.table_name}")
        for row in rows
        if not row.granted
    ]
