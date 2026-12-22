"""Worker schema preflight (Milestone 10D.2, Phase 2A.2B, F7).

A catalog double answers the preflight's read-only queries from the ORM's own
table definitions. No database: these prove the control flow and the
comparison logic, not what PostgreSQL's catalogs return.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError

from app.embeddings.dimensions import EMBEDDING_COLUMN_DIMENSION
from app.embeddings.errors import WorkerSchemaError
from app.repositories import embedding_schema_repository as schema
from app.scripts.run_document_embedding_worker import run
from app.services import document_embedding_service as svc


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        environment="test",
        embeddings_enabled=True,
        embedding_provider="fake",
        embedding_model_id=None,
        embedding_model_version=None,
        embedding_dimension=EMBEDDING_COLUMN_DIMENSION,
        embedding_batch_size=8,
        embedding_job_max_attempts=3,
        embedding_stale_processing_after_seconds=900,
    )


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows

    def scalar(self) -> Any:
        return self._rows[0] if self._rows else None


_STATUSES = (
    "'pending'::text, 'processing'::text, 'completed'::text, 'failed'::text, "
    "'blocked_ineligible'::text, 'held'::text"
)
_DEFINITIONS = {
    "ck_document_embedding_job_status": f"CHECK ((status = ANY (ARRAY[{_STATUSES}])))",
    "ck_document_embedding_job_held_has_reason": (
        "CHECK (((status <> 'held'::text) OR (hold_reason IS NOT NULL)))"
    ),
    "ck_document_embedding_job_delay_only_when_pending": (
        "CHECK (((retry_not_before IS NULL) OR (status = 'pending'::text)))"
    ),
    "ck_document_embedding_job_provider_wide_only_pending_or_held": (
        "CHECK (((NOT provider_wide) OR (status = ANY (ARRAY['pending'::text, 'held'::text]))))"
    ),
}


def _index(name: str, table: str, columns: list[str], predicate: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        table_name=table,
        columns=columns,
        predicate=predicate,
        is_unique=True,
        is_valid=True,
        is_ready=True,
        definition=f"CREATE UNIQUE INDEX {name} ON nexus.{table} ({', '.join(columns)}) "
        f"WHERE {predicate}",
    )


class _Catalog:
    """A compatible catalog built from the models; tests remove or change
    entries."""

    def __init__(self) -> None:
        self.columns: dict[tuple[str, str], str] = {}
        for model in (*schema._EMBEDDING_MODELS, *schema._EXISTING_MODELS):
            for column in model.__table__.columns:
                kind = schema._expected_type(column.type) or "other"
                self.columns[(model.__tablename__, column.name)] = kind
        # As PostgreSQL renders the 0022/0023 definitions.
        self.checks = {
            name: SimpleNamespace(name=name, definition=definition, validated=True)
            for name, definition in _DEFINITIONS.items()
        }
        self.indexes = {
            "ux_document_chunk_embedding_chunk_model": _index(
                "ux_document_chunk_embedding_chunk_model",
                "document_chunk_embedding",
                ["chunk_id", "embedding_model", "embedding_model_version"],
                None,
            ),
            "ux_document_embedding_job_one_active_per_target": _index(
                "ux_document_embedding_job_one_active_per_target",
                "document_embedding_job",
                ["document_extraction_id", "embedding_model", "embedding_model_version"],
                "(status = ANY (ARRAY['pending'::text, 'processing'::text, 'held'::text]))",
            ),
        }
        self.denied: set[tuple[str, str]] = set()
        self.schema_usage = True
        self.asked: list[tuple[str, str]] = []
        self.vector = True

    def answer(self, sql: str, params: Any = None) -> list[Any]:
        if "to_regtype" in sql:
            return [self.vector]
        if "has_schema_privilege" in sql:
            return [self.schema_usage]
        if "has_table_privilege" in sql:
            self.asked = list(zip(params["tables"], params["privileges"], strict=True))
            return [
                SimpleNamespace(table_name=t, privilege=p, granted=(t, p) not in self.denied)
                for t, p in self.asked
            ]
        if "pg_attribute" in sql and "pg_index" not in sql:
            return [
                SimpleNamespace(table_name=t, column_name=c, column_type=k)
                for (t, c), k in self.columns.items()
            ]
        if "pg_constraint" in sql:
            return list(self.checks.values())
        return list(self.indexes.values())


class _CatalogDb:
    """Answers catalog queries; records everything else that is attempted."""

    new: tuple[()] = ()
    dirty: tuple[()] = ()
    deleted: tuple[()] = ()

    def __init__(self, catalog: _Catalog | None = None, *, error: Exception | None = None) -> None:
        self.log: list[str] = []
        self.statements: list[str] = []
        self.catalog = catalog
        self.error = error

    def execute(self, statement: Any, params: Any = None) -> _Rows:
        self.log.append("execute")
        sql = str(statement)
        self.statements.append(sql)
        if self.error is not None:
            raise self.error
        if self.catalog is None:
            return _Rows([])
        return _Rows(self.catalog.answer(sql, params))

    def in_transaction(self) -> bool:
        return False

    def commit(self) -> None:
        self.log.append("commit")

    def rollback(self) -> None:
        self.log.append("rollback")

    def close(self) -> None:
        self.log.append("close")


def _spy_on_processing(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def spy(name: str, value: Any) -> Any:
        def fake(*_: Any, **__: Any) -> Any:
            calls.append(name)
            return value

        return fake

    jobs = svc.document_embedding_job_repository
    monkeypatch.setattr(jobs, "claim_next_pending", spy("claim", None))
    monkeypatch.setattr(jobs, "reclaim_stale_processing", spy("reclaim", []))
    monkeypatch.setattr(svc.audit_repository, "create_event", spy("audit", None))
    return calls


def _worker(db: _CatalogDb) -> int:
    return run(
        ["--max-tokens", "1000"], settings=_settings(), session_factory=lambda: db, service=svc
    )


def test_an_empty_schema_stops_the_worker_before_any_processing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _spy_on_processing(monkeypatch)
    db = _CatalogDb()

    assert _worker(db) == 1
    assert calls == []  # no audit write, no recovery, no claim
    assert "commit" not in db.log and "close" in db.log
    assert "schema" in capsys.readouterr().err


_JOB = "document_embedding_job"


def _set_check(catalog: _Catalog, suffix: str, definition: str) -> None:
    catalog.checks[f"ck_document_embedding_job_{suffix}"].definition = definition


def _drop_table(catalog: _Catalog) -> None:
    for key in [k for k in catalog.columns if k[0] == "embedding_call_log"]:
        del catalog.columns[key]


def _drop_scheduling_column(catalog: _Catalog) -> None:
    del catalog.columns[(_JOB, "retry_not_before")]


def _only_revision_0022(catalog: _Catalog) -> None:
    for column in ("retry_not_before", "provider_wide", "hold_reason", "held_at"):
        del catalog.columns[(_JOB, column)]
    _set_check(catalog, "status", "CHECK ((status = 'pending'::text))")
    del catalog.checks["ck_document_embedding_job_held_has_reason"]


def _wrong_type(catalog: _Catalog) -> None:
    catalog.columns[(_JOB, "retry_not_before")] = "timestamp without time zone"


def _wrong_width(catalog: _Catalog) -> None:
    catalog.columns[("document_chunk_embedding", "embedding")] = "vector(1536)"


def _status_without_held(catalog: _Catalog) -> None:
    _set_check(catalog, "status", "CHECK ((status = 'pending'::text))")


def _non_unique_index(catalog: _Catalog) -> None:
    catalog.indexes["ux_document_chunk_embedding_chunk_model"].is_unique = False


def _no_vector_type(catalog: _Catalog) -> None:
    catalog.vector = False


@pytest.mark.parametrize(
    ("break_it", "category", "affected"),
    [
        (_drop_table, "missing_capability", "table embedding_call_log"),
        (_drop_scheduling_column, "missing_capability", "retry_not_before"),
        (_only_revision_0022, "missing_capability", "provider_wide"),
        (_wrong_type, "incompatible_capability", "type of document_embedding_job.retry_not_before"),
        (_wrong_width, "incompatible_capability", "document_chunk_embedding.embedding"),
        (_status_without_held, "incompatible_capability", "ck_document_embedding_job_status"),
        (_non_unique_index, "incompatible_capability", "ux_document_chunk_embedding_chunk_model"),
        (_no_vector_type, "missing_capability", "type vector"),
    ],
)
def test_an_incompatible_schema_fails_closed(break_it: Any, category: str, affected: str) -> None:
    catalog = _Catalog()
    break_it(catalog)
    db = _CatalogDb(catalog)
    with pytest.raises(WorkerSchemaError) as raised:
        svc.verify_worker_schema(db)  # type: ignore[arg-type]
    assert raised.value.category == category
    assert any(affected in name for name in raised.value.problems)
    assert db.log[-1] == "rollback" and "commit" not in db.log


def test_a_compatible_schema_and_a_later_one_with_extra_objects_both_pass() -> None:
    catalog = _Catalog()
    svc.verify_worker_schema(_CatalogDb(catalog))  # type: ignore[arg-type]
    catalog.columns[(_JOB, "added_by_a_later_revision")] = "text"
    catalog.columns[("document_chunk_embedding", "embedding")] = "extensions.vector(1024)"
    db = _CatalogDb(catalog)
    svc.verify_worker_schema(db)  # type: ignore[arg-type]
    assert db.log[-1] == "rollback"  # no transaction is left open


def test_the_preflight_only_reads() -> None:
    db = _CatalogDb(_Catalog())
    svc.verify_worker_schema(db)  # type: ignore[arg-type]
    assert len(db.statements) == 6
    for sql in db.statements:
        assert sql.strip().upper().startswith("SELECT")
        assert not any(word in sql.upper() for word in ("CREATE ", "ALTER ", "DROP ", "INSERT "))


def _db_error(kind: type, sqlstate: str | None = None) -> Exception:
    orig = Exception("postgresql://user:SECRET-PASSWORD@host/db")
    orig.sqlstate = sqlstate  # type: ignore[attr-defined]
    return kind("SELECT secret", {}, orig)  # type: ignore[no-any-return]


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (_db_error(OperationalError), "database_unavailable"),
        (_db_error(ProgrammingError, "42501"), "insufficient_permissions"),
        (_db_error(ProgrammingError, "42P01"), "inspection_failed"),
        (ValueError("SECRET-PASSWORD"), "unexpected_preflight_error"),
    ],
)
def test_an_inspection_failure_is_classified_and_sanitized(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    category: str,
) -> None:
    calls = _spy_on_processing(monkeypatch)
    db = _CatalogDb(error=error)
    assert _worker(db) == 1
    assert calls == [] and db.log[-2:] == ["rollback", "close"]
    output = capsys.readouterr()
    assert category in output.err
    assert "SECRET" not in output.out + output.err


class _Lock:
    def __init__(self) -> None:
        self.released = False

    def acquire(self) -> bool:
        return True

    def assert_held(self) -> None: ...

    def release(self) -> None:
        self.released = True


def test_a_failed_preflight_releases_the_lock_and_calls_no_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _spy_on_processing(monkeypatch)
    lock = _Lock()
    requests: list[Any] = []
    spec = SimpleNamespace(
        provider="openai", model_id="m", model_version="v", dimension=EMBEDDING_COLUMN_DIMENSION
    )
    provider = SimpleNamespace(embed_documents=requests.append, close=lambda: None)
    db = _CatalogDb()
    code = run(
        ["--max-tokens", "1000"],
        settings=_settings(),
        session_factory=lambda: db,
        provider_factory=lambda _s: (provider, spec),
        service=svc,
        lock_factory=lambda *_: lock,
    )
    assert code == 1 and lock.released
    assert requests == [] and calls == []


def test_a_compatible_schema_lets_the_worker_proceed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _spy_on_processing(monkeypatch)
    assert _worker(_CatalogDb(_Catalog())) == 0
    assert calls == ["audit", "reclaim", "claim"]


@pytest.mark.parametrize(
    ("table", "column", "expected"),
    [
        (_JOB, "id", "uuid"),
        (_JOB, "status_note", "text"),
        (_JOB, "attempt_count", "integer"),
        (_JOB, "provider_wide", "boolean"),
        (_JOB, "retry_not_before", "timestamp with time zone"),
        ("document_chunk_embedding", "embedding", "vector(1024)"),
        ("embedding_call_log", "estimated_cost_usd", "numeric(12,6)"),
    ],
)
def test_the_required_types_are_the_catalog_spellings(
    table: str, column: str, expected: str
) -> None:
    assert _Catalog().columns[(table, column)] == expected


def test_every_embedding_column_has_a_checked_type() -> None:
    for model in schema._EMBEDDING_MODELS:
        for column in model.__table__.columns:
            assert schema._expected_type(column.type) is not None, column.name


# --- Phase 2A.2B.1: familiar names that enforce the wrong thing ------------------


def _check(suffix: str, definition: str) -> Any:
    return lambda catalog: _set_check(catalog, suffix, definition)


def _on_index(name: str, attribute: str, value: Any) -> Any:
    return lambda catalog: setattr(catalog.indexes[name], attribute, value)


def _unvalidated(catalog: _Catalog) -> None:
    catalog.checks["ck_document_embedding_job_status"].validated = False


_ACTIVE_INDEX = "ux_document_embedding_job_one_active_per_target"
_VECTOR_INDEX = "ux_document_chunk_embedding_chunk_model"


@pytest.mark.parametrize(
    ("break_it", "affected"),
    [
        (_check("status", "CHECK ((status <> 'held'::text))"), "job_status"),
        (
            _check("status", "CHECK ((status = ANY (ARRAY['pending'::text, 'held'::text])))"),
            "job_status",
        ),
        (
            _check("status", f"CHECK ((NOT (status = ANY (ARRAY[{_STATUSES}]))))"),
            "job_status",
        ),
        (_check("held_has_reason", "CHECK ((hold_reason IS NULL))"), "held_has_reason"),
        (
            _check("delay_only_when_pending", "CHECK ((retry_not_before IS NULL))"),
            "delay_only_when_pending",
        ),
        (
            _check("provider_wide_only_pending_or_held", "CHECK ((NOT provider_wide))"),
            "provider_wide_only_pending_or_held",
        ),
        (_unvalidated, "job_status"),
        (_on_index(_VECTOR_INDEX, "table_name", "document_chunk"), _VECTOR_INDEX),
        (_on_index(_VECTOR_INDEX, "columns", ["chunk_id"]), _VECTOR_INDEX),
        (_on_index(_VECTOR_INDEX, "predicate", "(revision > 1)"), _VECTOR_INDEX),
        (_on_index(_VECTOR_INDEX, "is_ready", False), _VECTOR_INDEX),
        (_on_index(_ACTIVE_INDEX, "columns", ["document_extraction_id"]), _ACTIVE_INDEX),
        (
            _on_index(
                _ACTIVE_INDEX,
                "predicate",
                "(status = ANY (ARRAY['pending'::text, 'held'::text]))",
            ),
            _ACTIVE_INDEX,
        ),
        (
            _on_index(_ACTIVE_INDEX, "predicate", "(status <> 'held'::text)"),
            _ACTIVE_INDEX,
        ),
    ],
    ids=[
        "status-excludes-held",
        "status-missing-states",
        "status-negated",
        "reason-not-required",
        "delay-never-allowed",
        "provider-wide-never-allowed",
        "not-validated",
        "wrong-table",
        "wrong-columns",
        "partial-upsert-index",
        "not-ready",
        "slot-columns",
        "slot-missing-state",
        "slot-negated",
    ],
)
def test_an_object_with_the_right_name_and_the_wrong_rule_fails(
    break_it: Any, affected: str
) -> None:
    catalog = _Catalog()
    break_it(catalog)
    with pytest.raises(WorkerSchemaError) as raised:
        svc.verify_worker_schema(_CatalogDb(catalog))  # type: ignore[arg-type]
    assert raised.value.category == "incompatible_capability"
    assert any(affected in name for name in raised.value.problems)


def test_equivalent_renderings_and_extra_states_still_pass() -> None:
    catalog = _Catalog()
    _set_check(
        catalog,
        "status",
        f"CHECK ((status)::text = ANY ((ARRAY[{_STATUSES}, 'added_later'::text])::text[]))",
    )
    _set_check(catalog, "held_has_reason", "CHECK (status <> 'held' OR hold_reason IS NOT NULL)")
    catalog.indexes[_VECTOR_INDEX].columns = [
        "embedding_model",
        "embedding_model_version",
        "chunk_id",
    ]
    svc.verify_worker_schema(_CatalogDb(catalog))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("table", "privilege"),
    [
        ("document_embedding_job", "UPDATE"),
        ("document_chunk_embedding", "INSERT"),
        ("embedding_call_log", "INSERT"),
        ("provenance", "INSERT"),
        ("research_document", "SELECT"),
    ],
)
def test_a_missing_privilege_fails_closed(table: str, privilege: str) -> None:
    catalog = _Catalog()
    catalog.denied.add((table, privilege))
    with pytest.raises(WorkerSchemaError) as raised:
        svc.verify_worker_schema(_CatalogDb(catalog))  # type: ignore[arg-type]
    assert raised.value.category == "insufficient_permissions"
    assert raised.value.problems == (f"{privilege} on {table}",)


def test_missing_schema_usage_fails_closed() -> None:
    catalog = _Catalog()
    catalog.schema_usage = False
    with pytest.raises(WorkerSchemaError) as raised:
        svc.verify_worker_schema(_CatalogDb(catalog))  # type: ignore[arg-type]
    assert raised.value.category == "insufficient_permissions"


def test_only_the_privileges_the_worker_uses_are_asked_for() -> None:
    catalog = _Catalog()
    svc.verify_worker_schema(_CatalogDb(catalog))  # type: ignore[arg-type]
    assert {p for _t, p in catalog.asked} == {"SELECT", "INSERT", "UPDATE"}
    assert ("research_document", "UPDATE") not in catalog.asked
