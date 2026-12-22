"""Gated two-connection tests for embedding claim ownership (Milestone 10D.2,
Phase 2A.2B.1).

**These have never been run.** They need the disposable database and the
fail-closed configuration in `embedding_db_guard`; without it every test is
skipped or refused before any connection.

Two connections cannot see each other's uncommitted rows, so unlike the other
embedding tests these **commit**. The extra connections come from the engine
the guard has already verified, while its permission is held. Each test uses a
model name of its own, so no claim can reach another test's job, and its job,
vector and call-log rows are deleted afterwards. The seeded issuer, document,
extraction, chunk and provenance rows stay in the disposable database.

Nothing sleeps: a conflict is bounded by PostgreSQL's `lock_timeout`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.domain.document_embedding_job import DocumentEmbeddingJob, DocumentEmbeddingJobCreate
from app.embeddings.dimensions import EmbeddingModelSpec
from app.embeddings.errors import EmbeddingJobSupersededError
from app.embeddings.processor import JobContext, PersistItem
from app.repositories import (
    document_chunk_embedding_repository,
    document_chunk_repository,
    document_embedding_job_repository,
)
from app.services.document_embedding_service import SqlJobStore
from tests.integration.embedding_db_guard import embedding_db_session  # noqa: F401
from tests.integration.test_document_chunk_repository import (
    _chunk_create,
    _seed_issuer,
    _seed_research_document,
)
from tests.integration.test_document_embedding_repositories import (
    _DIM,
    _seed_current_extraction,
)

_LOCK_NOT_AVAILABLE = "55P03"


@dataclass
class _Queue:
    engine: Engine
    spec: EmbeddingModelSpec
    job_id: uuid.UUID
    research_document_id: uuid.UUID
    document_extraction_id: uuid.UUID
    chunk_id: uuid.UUID
    sessions: list[Session]

    def session(self) -> Session:
        """A session on a connection of its own, with bounded waits."""
        connection = self.engine.connect()
        connection.execute(text("SET lock_timeout = '3s'"))
        connection.execute(text("SET statement_timeout = '30s'"))
        connection.commit()
        session = Session(bind=connection, autoflush=False)
        self.sessions.append(session)
        return session

    def claim(self, db: Session) -> DocumentEmbeddingJob:
        job = document_embedding_job_repository.claim_next_pending(
            db,
            provider=self.spec.provider,
            model=self.spec.model_id,
            model_version=self.spec.model_version,
        )
        assert job is not None and job.status_note is not None
        db.commit()
        return job

    def recover(self, db: Session) -> list[DocumentEmbeddingJob]:
        recovered = document_embedding_job_repository.reclaim_stale_processing(
            db,
            provider=self.spec.provider,
            model=self.spec.model_id,
            stale_after=datetime.now(UTC) + timedelta(minutes=1),
            max_attempts=10,
        )
        db.commit()
        return recovered

    def context(self, job: DocumentEmbeddingJob) -> JobContext:
        assert job.status_note is not None
        return JobContext(
            job_id=job.id,
            research_document_id=job.research_document_id,
            document_extraction_id=job.document_extraction_id,
            document_title="Test Credit Agreement",
            attempt_count=job.attempt_count,
            claim_token=job.status_note,
        )

    def current(self, db: Session) -> DocumentEmbeddingJob:
        db.rollback()
        job = document_embedding_job_repository.get_job(db, self.job_id)
        assert job is not None
        db.rollback()
        return job

    def fingerprints(self, db: Session) -> dict[uuid.UUID, str]:
        db.rollback()
        found = document_chunk_embedding_repository.get_fingerprints_for_extraction(
            db,
            document_extraction_id=self.document_extraction_id,
            model=self.spec.model_id,
            version=self.spec.model_version,
        )
        db.rollback()
        return found


def _token(job: DocumentEmbeddingJob) -> str:
    assert job.status_note is not None
    return job.status_note


@pytest.fixture
def queue(embedding_db_session: Session) -> Iterator[_Queue]:  # noqa: F811
    engine = embedding_db_session.get_bind().engine
    model = f"fake-concurrency-{uuid.uuid4().hex}"
    spec = EmbeddingModelSpec("fake", model, "fake-1", _DIM)
    seed = Session(bind=engine, autoflush=False)
    sessions: list[Session] = []
    job_id: uuid.UUID | None = None
    try:
        issuer = _seed_issuer(seed)
        document = _seed_research_document(seed, issuer.id)
        extraction_id = _seed_current_extraction(seed, document.id)
        chunk = document_chunk_repository.create_chunks(
            seed,
            [
                _chunk_create(
                    extraction_id=extraction_id,
                    document_id=document.id,
                    issuer_id=document.issuer_id,
                    index=0,
                    content="Synthetic passage for the concurrency tests.",
                )
            ],
        )[0]
        job = document_embedding_job_repository.create_pending(
            seed,
            DocumentEmbeddingJobCreate(
                research_document_id=document.id,
                document_extraction_id=extraction_id,  # type: ignore[arg-type]
                embedding_provider=spec.provider,
                embedding_model=spec.model_id,
                embedding_model_version=spec.model_version,
                dimension=_DIM,
            ),
        )
        job_id = job.id
        seed.commit()
        yield _Queue(
            engine,
            spec,
            job.id,
            document.id,
            extraction_id,  # type: ignore[arg-type]
            chunk.id,
            sessions,
        )
    finally:
        # Release every lock before deleting.
        for session in sessions:
            connection = session.get_bind()
            session.close()
            connection.close()  # type: ignore[union-attr]
        seed.rollback()
        if job_id is not None:
            for table, column in (
                ("document_chunk_embedding", "job_id"),
                ("embedding_call_log", "job_id"),
                ("document_embedding_job", "id"),
            ):
                seed.execute(
                    text(f"DELETE FROM nexus.{table} WHERE {column} = :job"),  # noqa: S608
                    {"job": job_id},
                )
            seed.commit()
        seed.close()


def test_the_connections_are_independent(queue: _Queue) -> None:
    pids = {queue.session().execute(text("SELECT pg_backend_pid()")).scalar() for _ in range(2)}
    assert len(pids) == 2


def test_a_recovered_and_reclaimed_job_refuses_the_first_worker(queue: _Queue) -> None:
    first, second = queue.session(), queue.session()
    old = queue.claim(first)
    assert [j.id for j in queue.recover(second)] == [queue.job_id]
    new = queue.claim(second)

    with pytest.raises(EmbeddingJobSupersededError):
        SqlJobStore(first).mark_completed(queue.context(old), chunk_total=1)

    current = queue.current(second)
    assert current.status.value == "processing" and current.status_note == new.status_note


def test_a_held_ownership_lock_blocks_recovery_and_a_second_writer(queue: _Queue) -> None:
    owner, other = queue.session(), queue.session()
    job = queue.claim(owner)
    document_embedding_job_repository.lock_owned_job(owner, job.id, claim_token=_token(job))

    assert queue.recover(other) == []  # `SKIP LOCKED`
    with pytest.raises(OperationalError) as raised:
        document_embedding_job_repository.lock_owned_job(other, job.id, claim_token=_token(job))
    assert getattr(raised.value.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE
    other.rollback()

    owner.rollback()
    assert [j.id for j in queue.recover(other)] == [queue.job_id]
    with pytest.raises(EmbeddingJobSupersededError):
        document_embedding_job_repository.lock_owned_job(owner, job.id, claim_token=_token(job))
    owner.rollback()


def test_stale_vectors_cannot_replace_the_replacement_workers(queue: _Queue) -> None:
    first, second = queue.session(), queue.session()
    old = queue.claim(first)
    queue.recover(second)
    new = queue.claim(second)
    store = SqlJobStore(second)
    store.persist_batch(
        queue.context(new), queue.spec, [PersistItem(queue.chunk_id, "a" * 64, [0.01] * _DIM)]
    )
    store.mark_completed(queue.context(new), chunk_total=1)

    with pytest.raises(EmbeddingJobSupersededError):
        SqlJobStore(first).persist_batch(
            queue.context(old), queue.spec, [PersistItem(queue.chunk_id, "b" * 64, [0.02] * _DIM)]
        )

    assert queue.fingerprints(second) == {queue.chunk_id: "a" * 64}
    assert queue.current(second).status.value == "completed"


def test_a_rolled_back_protected_write_releases_the_lock(queue: _Queue) -> None:
    owner, other = queue.session(), queue.session()
    job = queue.claim(owner)
    document_embedding_job_repository.requeue_pending(
        owner,
        job.id,
        claim_token=_token(job),
        error_classification=None,
        error_message=None,
        note="abandoned",
        refund_attempt=True,
    )
    owner.rollback()  # the controlled failure

    document_embedding_job_repository.lock_owned_job(other, job.id, claim_token=_token(job))
    other.rollback()
    SqlJobStore(owner).mark_completed(queue.context(job), chunk_total=1)
    assert queue.current(other).status.value == "completed"


def test_a_reused_attempt_number_does_not_revive_an_old_claim(queue: _Queue) -> None:
    first, second = queue.session(), queue.session()
    old = queue.claim(first)
    SqlJobStore(first).requeue(
        queue.context(old),
        error_classification=None,
        error_message=None,
        note="budget_stop:token_budget_exhausted",
        refund_attempt=True,
    )
    new = queue.claim(second)
    assert new.attempt_count == old.attempt_count and new.status_note != old.status_note

    with pytest.raises(EmbeddingJobSupersededError):
        SqlJobStore(first).mark_failed(
            queue.context(old), error_classification="deterministic", error_message="m"
        )

    SqlJobStore(second).mark_completed(queue.context(new), chunk_total=1)
    assert queue.current(first).status.value == "completed"
