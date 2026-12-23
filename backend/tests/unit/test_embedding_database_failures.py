"""A database failure is not a document failure (Milestone 10D.2, Phase
2A.2B, F5). Real SQLAlchemy exception types raised by a session double; how
PostgreSQL and the driver actually fail is not exercised."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.exc import DataError, IntegrityError, OperationalError, PendingRollbackError

from app.embeddings.budget import EmbeddingRunBudget
from app.embeddings.errors import (
    EmbeddingAuthError,
    EmbeddingRateLimitError,
    EmbeddingTransientError,
)
from app.embeddings.fake import FakeEmbeddingProvider
from app.embeddings.processor import JobResult, ProcessorConfig, run_job
from app.repositories import document_embedding_job_repository as repo
from app.scripts.run_document_embedding_worker import run
from app.services import document_embedding_service as svc

from .embedding_session_double import NOW, JobDb, sql_store
from .embedding_support import SPEC
from .test_embedding_schema_preflight import _settings

MAX_ATTEMPTS = 3
_SECRET = "SECRET-PASSWORD-AND-DOCUMENT-TEXT"


def db_error(kind: type = OperationalError, sqlstate: str | None = None) -> Any:
    orig = Exception(_SECRET)
    orig.sqlstate = sqlstate  # type: ignore[attr-defined]
    return kind(f"UPDATE {_SECRET}", {"p": _SECRET}, orig)


def _run(
    monkeypatch: pytest.MonkeyPatch,
    db: JobDb,
    provider: FakeEmbeddingProvider,
    *,
    arrange: Any,
    attempt: int = MAX_ATTEMPTS,
) -> tuple[JobResult, EmbeddingRunBudget]:
    """Claims on the final attempt by default, where a misclassified database
    failure would end the job for good."""
    store = sql_store(monkeypatch, db)
    db.row.attempt_count = attempt - 1
    db.commit()
    job = db.claim()
    arrange(db)
    budget = EmbeddingRunBudget(max_tokens=1_000_000)
    config = ProcessorConfig(
        batch_size=2, max_attempts=MAX_ATTEMPTS, clock=lambda: NOW, jitter=lambda: 0.0
    )
    result = run_job(job, store=store, provider=provider, spec=SPEC, budget=budget, config=config)
    return result, budget


def _fail(name: str, error: Exception | None = None) -> Any:
    return lambda db: db.fail.__setitem__(name, error or db_error())


def _commits(*script: Any) -> Any:
    return lambda db: db.commit_script.extend(script)


def _assert_left_for_recovery(db: JobDb, result: JobResult) -> None:
    assert db.row.status == "processing"  # not failed, not rewritten
    assert result.outcome.value == "unrecorded" and result.abort_run is True
    assert result.recording_error is not None
    assert _SECRET not in repr(result)


@pytest.mark.parametrize("stage", ["eligibility", "chunks", "fingerprints"])
def test_a_read_failure_before_the_request_sends_nothing_and_fails_nothing(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    db, provider = JobDb(), FakeEmbeddingProvider()
    result, _ = _run(monkeypatch, db, provider, arrange=_fail(stage))
    _assert_left_for_recovery(db, result)
    assert provider.call_count == 0


@pytest.mark.parametrize(
    "stage", ["ledger", "upsert", "execute", "flush"], ids=["ledger", "vectors", "lock", "flush"]
)
def test_a_write_failure_after_the_response_is_not_a_document_failure(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    db, provider = JobDb(), FakeEmbeddingProvider()
    result, budget = _run(monkeypatch, db, provider, arrange=_fail(stage))
    _assert_left_for_recovery(db, result)
    assert provider.call_count == 1 and budget.requests_made == 1  # not sent again
    assert db.published == []


@pytest.mark.parametrize("landed", [False, True])
@pytest.mark.parametrize("which", [1, 2, 3], ids=["ledger", "vectors", "completion"])
def test_an_unknown_commit_outcome_is_not_retried_or_overwritten(
    monkeypatch: pytest.MonkeyPatch, which: int, landed: bool
) -> None:
    db, provider = JobDb(), FakeEmbeddingProvider()
    script = [None] * (which - 1) + [(db_error(), landed)]
    result, _ = _run(monkeypatch, db, provider, arrange=_commits(*script))
    assert result.outcome.value == "unrecorded" and result.abort_run is True
    assert result.recording_error == "commit_outcome_unknown"
    assert provider.call_count == 1
    expected = "completed" if which == 3 and landed else "processing"
    assert db.row.status == expected
    assert not db.commit_script and db.log[-1] in {"rollback", "commit"}


@pytest.mark.parametrize(
    ("error", "stage"),
    [
        (EmbeddingTransientError("net"), "ledger"),
        (EmbeddingTransientError("net"), "execute"),
        (EmbeddingRateLimitError("429", retry_after_seconds=60), "execute"),
        (EmbeddingAuthError("401"), "audit"),
    ],
    ids=["ledger", "retry", "rate-limit", "hold"],
)
def test_a_failure_while_saving_a_provider_error_stops_without_more_writes(
    monkeypatch: pytest.MonkeyPatch, error: Exception, stage: str
) -> None:
    db, provider = JobDb(), FakeEmbeddingProvider()
    provider.fail_next(error)
    result, _ = _run(monkeypatch, db, provider, arrange=_fail(stage), attempt=1)
    _assert_left_for_recovery(db, result)
    assert result.provider_error == type(error).__name__


@pytest.mark.parametrize(
    "error",
    [
        db_error(PendingRollbackError),
        db_error(OperationalError, "40001"),
        db_error(OperationalError, "40P01"),
    ],
    ids=["invalid-transaction", "serialization", "deadlock"],
)
def test_other_transaction_failures_outside_persistence_do_not_fail_the_job(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    db = JobDb()
    result, _ = _run(monkeypatch, db, FakeEmbeddingProvider(), arrange=_fail("eligibility", error))
    _assert_left_for_recovery(db, result)


def test_a_rollback_failure_does_not_replace_the_original_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = JobDb()

    def arrange(session: JobDb) -> None:
        session.fail["upsert"] = db_error()
        session.fail["rollback"] = RuntimeError("rollback broke too")

    result, _ = _run(monkeypatch, db, FakeEmbeddingProvider(), arrange=arrange)
    assert result.outcome.value == "unrecorded"
    assert result.recording_error == "database_unavailable"


@pytest.mark.parametrize(
    "error",
    [
        db_error(IntegrityError, "23505"),
        db_error(DataError, "22000"),
        db_error(OperationalError, "40001"),
    ],
    ids=["integrity", "data", "serialization"],
)
@pytest.mark.parametrize(("attempt", "status"), [(1, "pending"), (MAX_ATTEMPTS, "failed")])
def test_a_rejected_vector_write_on_a_working_database_keeps_the_bounded_retry(
    monkeypatch: pytest.MonkeyPatch, error: Exception, attempt: int, status: str
) -> None:
    """Characterization: the existing policy, so it cannot loop for ever."""
    db = JobDb()
    result, _ = _run(
        monkeypatch,
        db,
        FakeEmbeddingProvider(),
        arrange=_fail("upsert", error),
        attempt=attempt,
    )
    assert db.row.status == status and db.published == []
    assert _SECRET not in str(db.row.error_message)


# --- worker level ---------------------------------------------------------------


@pytest.mark.parametrize("stage", ["reclaim", "claim", "document"])
def test_a_database_failure_in_the_worker_exits_cleanly_without_a_provider_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stage: str
) -> None:
    db, provider = JobDb(), FakeEmbeddingProvider()
    sql_store(monkeypatch, db)
    monkeypatch.setattr(svc.embedding_schema_repository, "find_schema_problems", lambda _db: [])
    jobs = svc.document_embedding_job_repository

    def broken(*_: Any, **__: Any) -> Any:
        raise db_error()

    monkeypatch.setattr(jobs, "reclaim_stale_processing", lambda *_a, **_k: [])
    if stage == "reclaim":
        monkeypatch.setattr(jobs, "reclaim_stale_processing", broken)
    elif stage == "claim":
        monkeypatch.setattr(jobs, "claim_next_pending", broken)
    else:
        monkeypatch.setattr(svc.research_document_repository, "get_document", broken)
    provider_factory = lambda _s: (provider, SPEC)  # noqa: E731

    code = run(
        ["--max-tokens", "100"],
        settings=_settings(),
        session_factory=lambda: db,
        provider_factory=provider_factory,
        service=svc,
    )

    output = capsys.readouterr()
    assert code == 1 and provider.call_count == 0 and db.log[-1] == "close"
    assert "database_unavailable" in output.err
    assert _SECRET not in output.out + output.err


def test_stale_recovery_still_counts_the_attempt_a_database_failure_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Characterization of a remaining limit, not a goal. The claim consumed
    the attempt, and recovery cannot tell a database failure from a dead
    worker, so on the last attempt the job still ends `failed` later."""
    db = JobDb()
    result, _ = _run(monkeypatch, db, FakeEmbeddingProvider(), arrange=_fail("upsert"))
    assert result.outcome.value == "unrecorded" and db.row.status == "processing"

    repo.reclaim_stale_processing(
        db,  # type: ignore[arg-type]
        provider=SPEC.provider,
        model=SPEC.model_id,
        stale_after=NOW.replace(year=2027),
        max_attempts=MAX_ATTEMPTS,
    )

    assert db.row.status == "failed" and "stale processing" in str(db.row.error_message)


# --- Phase 2A.2B.1: a rejected bookkeeping write is not a document defect --------


@pytest.mark.parametrize(
    ("arrange", "provider_error"),
    [
        (_fail("ledger", db_error(IntegrityError, "23503")), None),
        (_commits(None, None, (db_error(IntegrityError, "23514"), False)), None),
        (_fail("ledger", db_error(DataError, "22003")), EmbeddingTransientError("net")),
    ],
    ids=["call-log", "completion", "call-log-after-provider-error"],
)
def test_a_rejected_bookkeeping_write_stops_the_run_and_fails_no_document(
    monkeypatch: pytest.MonkeyPatch, arrange: Any, provider_error: Exception | None
) -> None:
    db, provider = JobDb(), FakeEmbeddingProvider()
    if provider_error is not None:
        provider.fail_next(provider_error)
    result, _ = _run(monkeypatch, db, provider, arrange=arrange)
    _assert_left_for_recovery(db, result)
    assert result.recording_error == "constraint_violation"
    assert provider.call_count == 1
