"""A transaction-aware session double holding one embedding job row, shared by
the Phase 2A.2B tests.

It applies a statement's ANDed `column <op> value` clauses to the row, stages
job and vector writes until `commit`, and restores the row on `rollback`. It
is not PostgreSQL: row locks, isolation and real commit outcomes are not
modelled.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.embeddings.processor import JobContext
from app.models.document_embedding_job import DocumentEmbeddingJob as JobModel
from app.repositories import document_embedding_job_repository as repo
from app.services import document_embedding_service as svc

from .embedding_support import ELIGIBLE, SPEC, make_chunks

NOW = datetime(2026, 11, 2, 12, 0, 0, tzinfo=UTC)
_COLUMNS = [column.name for column in JobModel.__table__.columns]


def job_row() -> JobModel:
    values: dict[str, Any] = {name: None for name in _COLUMNS}
    values.update(
        id=uuid.UUID(int=999),
        research_document_id=uuid.UUID(int=1000),
        document_extraction_id=uuid.UUID(int=1001),
        embedding_provider=SPEC.provider,
        embedding_model=SPEC.model_id,
        embedding_model_version=SPEC.model_version,
        dimension=SPEC.dimension,
        status="pending",
        attempt_count=0,
        chunks_embedded=0,
        chunks_replaced=0,
        provider_wide=False,
        created_at=NOW - timedelta(hours=1),
    )
    return JobModel(**values)


class JobDb:
    new: tuple[()] = ()
    dirty: tuple[()] = ()
    deleted: tuple[()] = ()

    def __init__(self) -> None:
        self.row = job_row()
        self.published: list[Any] = []
        self.staged: list[Any] = []
        self.log: list[str] = []
        self.commits = 0
        self.open = False
        self._snapshot = self._values()
        # Test hooks: raised by the next matching operation.
        self.fail: dict[str, Exception] = {}
        # One entry per later commit: `None` succeeds, `(error, landed)` raises,
        # `landed` saying whether the database kept the changes.
        self.commit_script: list[tuple[Exception, bool] | None] = []

    def _values(self) -> dict[str, Any]:
        return {name: getattr(self.row, name) for name in _COLUMNS}

    def _maybe_fail(self, name: str) -> None:
        error = self.fail.get(name)
        if error is not None:
            raise error

    def in_transaction(self) -> bool:
        return self.open

    def get(self, _model: Any, key: uuid.UUID) -> JobModel | None:
        self.open = True
        self._maybe_fail("read")
        return self.row if key == self.row.id else None

    def execute(self, statement: Any, params: Any = None) -> Any:
        self.open = True
        if statement._limit_clause is None:  # the claim-ownership queries
            self._maybe_fail("execute" if statement._for_update_arg is not None else "verify")
        if statement._limit_clause is not None:  # the claim query
            matched = [self.row] if self.row.status == "pending" else []
        else:
            where = statement.whereclause
            clauses = list(getattr(where, "clauses", [where]))
            owned = all(self._matches(c) for c in clauses)
            matched = [self.row] if owned else []
        self.log.append("select_job")
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(
                first=lambda: matched[0] if matched else None, all=lambda: matched
            )
        )

    def _matches(self, clause: Any) -> bool:
        actual = getattr(self.row, clause.left.key)
        if not hasattr(clause.right, "value"):  # `column IS NULL`
            return actual is None
        return bool(clause.operator(actual, clause.right.value))

    def flush(self) -> None:
        self.open = True
        self._maybe_fail("flush")

    def refresh(self, _row: Any) -> None: ...

    def commit(self) -> None:
        self.log.append("commit")
        self._maybe_fail("commit")
        scripted = self.commit_script.pop(0) if self.commit_script else None
        if scripted is not None:
            error, landed = scripted
            if landed:
                self._apply()
            raise error
        self._apply()

    def _apply(self) -> None:
        self.commits += 1
        self.published += self.staged
        self.staged = []
        self._snapshot = self._values()
        self.open = False

    def rollback(self) -> None:
        self.log.append("rollback")
        for name, value in self._snapshot.items():
            setattr(self.row, name, value)
        self.staged = []
        self.open = False
        self._maybe_fail("rollback")

    def close(self) -> None:
        self.log.append("close")

    # --- helpers ---------------------------------------------------------------

    def claim(self, *, now: datetime = NOW) -> JobContext:
        """What `process_next_job` does: claim, commit, build the context."""
        job = repo.claim_next_pending(
            self,  # type: ignore[arg-type]
            provider=SPEC.provider,
            model=SPEC.model_id,
            model_version=SPEC.model_version,
            now=now,
        )
        assert job is not None
        self.commit()
        assert job.status_note is not None
        return JobContext(
            job_id=job.id,
            research_document_id=job.research_document_id,
            document_extraction_id=job.document_extraction_id,
            document_title="Synthetic",
            attempt_count=job.attempt_count,
            claim_token=job.status_note,
        )

    def supersede(self, *, now: datetime = NOW) -> JobContext:
        """Recovery returns the job to the queue and another attempt claims it.
        The attempt is refunded and the clock reused, so neither the attempt
        number nor the start time tells the two claims apart."""
        self.row.status = "pending"
        self.row.started_at = None
        self.row.attempt_count -= 1
        self.row.status_note = "reclaimed_stale_processing"
        self.commit()
        return self.claim(now=now)

    def state(self) -> dict[str, Any]:
        return self._values()


def sql_store(monkeypatch: pytest.MonkeyPatch, db: JobDb, *, chunks: int = 2) -> svc.SqlJobStore:
    """The production `SqlJobStore` and job repository; the other repositories
    are replaced."""

    def upsert(session: JobDb, *, items: Any, **_: Any) -> Any:
        session.open = True
        session._maybe_fail("upsert")
        session.log.append("upsert")
        session.staged += [item.chunk_id for item in items]
        return SimpleNamespace(inserted=len(items), replaced=0, unchanged=0)

    def write(name: str) -> Any:
        def fake(session: JobDb, *_: Any, **__: Any) -> None:
            session.open = True
            session._maybe_fail(name)
            session.log.append(name)

        return fake

    def read(name: str, value: Any) -> Any:
        def fake(session: JobDb, *_: Any, **__: Any) -> Any:
            session.open = True
            session._maybe_fail(name)
            return value

        return fake

    rows = [
        SimpleNamespace(id=c.chunk_id, chunk_index=c.chunk_index, section_path=None, content="x")
        for c in make_chunks(chunks)
    ]
    monkeypatch.setattr(
        svc.public_document_approval_repository, "load_eligibility_facts", read("eligibility", None)
    )
    monkeypatch.setattr(svc.document_chunk_repository, "list_for_extraction", read("chunks", rows))
    monkeypatch.setattr(
        svc.document_chunk_embedding_repository,
        "get_fingerprints_for_extraction",
        read("fingerprints", {}),
    )
    monkeypatch.setattr(svc.document_chunk_embedding_repository, "upsert_batch", upsert)
    monkeypatch.setattr(svc.embedding_call_log_repository, "create_call_log", write("ledger"))
    monkeypatch.setattr(svc.audit_repository, "create_event", write("audit"))
    monkeypatch.setattr(svc.SqlJobStore, "_ensure_job_provenance", lambda *_: uuid.uuid4())
    scope = SimpleNamespace(name="test", evaluate=lambda _facts: ELIGIBLE)
    return svc.SqlJobStore(db, scope=scope)  # type: ignore[arg-type]
