"""A superseded worker cannot change a job or publish its results (Milestone
10D.2, Phase 2A.2B, F1). Session double only: the row lock that makes the check
atomic in PostgreSQL is not exercised here."""

from __future__ import annotations

from typing import Any

import pytest

from app.embeddings.budget import EmbeddingRunBudget
from app.embeddings.errors import (
    EmbeddingAuthError,
    EmbeddingConfigurationError,
    EmbeddingJobSupersededError,
    EmbeddingRateLimitError,
)
from app.embeddings.fake import FakeEmbeddingProvider
from app.embeddings.processor import PersistItem, ProcessorConfig, run_job
from app.repositories import document_embedding_job_repository as repo
from app.scripts.run_document_embedding_worker import run
from app.services import document_embedding_service as svc

from .embedding_session_double import NOW, JobDb, sql_store
from .embedding_support import ELIGIBLE, SPEC, make_chunks
from .test_embedding_database_failures import db_error
from .test_embedding_schema_preflight import _settings

_ITEMS = [PersistItem(chunk_id=make_chunks(1)[0].chunk_id, fingerprint="f" * 64, vector=[0.0])]

_MUTATIONS: dict[str, Any] = {
    "complete": lambda store, job: store.mark_completed(job, chunk_total=2),
    "fail": lambda store, job: store.mark_failed(
        job, error_classification="deterministic", error_message="m"
    ),
    "retry": lambda store, job: store.requeue(
        job, error_classification="transient", error_message="m", note="n", refund_attempt=True
    ),
    "hold": lambda store, job: store.hold(
        job,
        reason="provider_configuration",
        provider_wide=True,
        error_classification="deterministic",
        error_message="m",
        refund_attempt=True,
    ),
    "block": lambda store, job: store.mark_blocked(job, reason="archived"),
    "publish": lambda store, job: store.persist_batch(job, SPEC, _ITEMS),
}


def _config() -> ProcessorConfig:
    return ProcessorConfig(batch_size=2, max_attempts=3, clock=lambda: NOW, jitter=lambda: 0.0)


@pytest.mark.parametrize("name", list(_MUTATIONS))
def test_the_current_owner_can_make_each_transition(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    db = JobDb()
    store = sql_store(monkeypatch, db)
    job = db.claim()
    before = db.state()
    _MUTATIONS[name](store, job)
    assert db.open is False
    assert db.state() != before or db.published


@pytest.mark.parametrize("name", list(_MUTATIONS))
def test_a_superseded_worker_changes_nothing(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    db = JobDb()
    store = sql_store(monkeypatch, db)
    old = db.claim()
    db.supersede()
    replacement = db.state()

    raised = None
    try:
        _MUTATIONS[name](store, old)
    except Exception as exc:  # noqa: BLE001 - the type is asserted below
        raised = type(exc).__name__

    assert db.state() == replacement and db.published == []
    assert "audit" not in db.log and db.open is False
    assert raised == "EmbeddingJobSupersededError"


def test_ownership_is_locked_before_any_vector_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = JobDb()
    store = sql_store(monkeypatch, db)
    job = db.claim()
    db.log.clear()
    store.persist_batch(job, SPEC, _ITEMS)
    assert db.log.index("select_job") < db.log.index("upsert")
    assert db.log.count("commit") == 1  # the lock is held until the vectors commit


class _SupersedingProvider(FakeEmbeddingProvider):
    """Another attempt takes the job while this request is in flight."""

    def __init__(self, db: JobDb, *, error: Exception | None = None) -> None:
        super().__init__()
        self.db, self.error = db, error

    def embed_documents(self, texts: Any) -> Any:
        self.db.supersede()
        self.replacement = self.db.state()
        if self.error is not None:
            self.fail_next(self.error)
        return super().embed_documents(texts)


@pytest.mark.parametrize("error", [None, EmbeddingRateLimitError("429", retry_after_seconds=60)])
def test_ownership_lost_during_the_provider_call_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    db = JobDb()
    store = sql_store(monkeypatch, db, chunks=4)
    job = db.claim()
    provider = _SupersedingProvider(db, error=error)
    budget = EmbeddingRunBudget(max_tokens=1_000_000)

    result = run_job(
        job, store=store, provider=provider, spec=SPEC, budget=budget, config=_config()
    )

    assert db.state() == provider.replacement and db.published == []
    assert result.outcome.value == "superseded"
    assert provider.call_count == 1  # no second batch for a job that is not ours
    assert budget.requests_made == 1 and "ledger" in db.log  # the spend still counts
    assert result.abort_run is (error is not None)  # a vendor limit still ends the run


# --- Phase 2A.2B.1 ---------------------------------------------------------------


def _process(monkeypatch: pytest.MonkeyPatch, db: JobDb, arrange: Any) -> tuple[Any, Any]:
    store = sql_store(monkeypatch, db, chunks=4)
    job = db.claim()
    provider = FakeEmbeddingProvider()
    arrange(db)
    result = run_job(
        job,
        store=store,
        provider=provider,
        spec=SPEC,
        budget=EmbeddingRunBudget(max_tokens=1_000_000),
        config=_config(),
    )
    return result, provider


def test_a_claim_already_superseded_is_not_sent_to_the_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = JobDb()
    result, provider = _process(monkeypatch, db, lambda session: session.supersede())
    assert provider.call_count == 0 and db.published == []
    assert result.outcome.value == "superseded"


def test_a_claim_superseded_between_batches_sends_no_further_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = JobDb()

    def arrange(session: JobDb) -> None:
        commit = session.commit

        def commit_then_supersede() -> None:
            vectors_landed = bool(session.staged)
            commit()
            if vectors_landed:
                session.commit = commit  # type: ignore[method-assign]
                session.supersede()

        session.commit = commit_then_supersede  # type: ignore[method-assign]

    result, provider = _process(monkeypatch, db, arrange)
    assert provider.call_count == 1 and len(db.published) == 2
    assert result.outcome.value == "superseded" and result.embedded == 2


def test_a_failed_ownership_check_is_a_database_failure_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = JobDb()
    error = db_error()
    result, provider = _process(monkeypatch, db, lambda s: s.fail.__setitem__("verify", error))
    assert provider.call_count == 0 and db.row.status == "processing"
    assert result.outcome.value == "unrecorded" and result.recording_error is not None


@pytest.mark.parametrize("token", [None, "", "reclaimed_stale_processing", "claim:"])
def test_only_a_real_claim_token_proves_ownership(token: str | None) -> None:
    """A job claimed before tokens existed keeps whatever note it had."""
    db = JobDb()
    db.row.status, db.row.status_note = "processing", token
    with pytest.raises(EmbeddingJobSupersededError):
        repo.lock_owned_job(db, db.row.id, claim_token=token)  # type: ignore[arg-type]


def test_the_claim_token_is_not_part_of_the_printed_job() -> None:
    db = JobDb()
    job = db.claim()
    assert job.claim_token.removeprefix("claim:") not in repr(job)


def test_recovery_of_a_spent_job_drops_the_token_and_says_the_outcome_is_unknown() -> None:
    db = JobDb()
    db.row.attempt_count = 2
    db.commit()
    job = db.claim()
    repo.reclaim_stale_processing(
        db,  # type: ignore[arg-type]
        provider=SPEC.provider,
        model=SPEC.model_id,
        stale_after=NOW.replace(year=2027),
        max_attempts=3,
    )
    assert db.row.status == "failed"
    assert db.row.status_note == "attempts_exhausted_outcome_unknown"
    assert job.claim_token not in str(db.row.error_message)
    assert "not a confirmed document failure" in str(db.row.error_message)


def _worker(monkeypatch: pytest.MonkeyPatch, error: Exception | None) -> int:
    db = JobDb()
    sql_store(monkeypatch, db)
    monkeypatch.setattr(svc.PUBLIC_ALLOWLIST_SCOPE.__class__, "evaluate", lambda *_: ELIGIBLE)
    monkeypatch.setattr(svc.embedding_schema_repository, "find_schema_problems", lambda _db: [])
    jobs = svc.document_embedding_job_repository
    monkeypatch.setattr(jobs, "reclaim_stale_processing", lambda *_a, **_k: [])
    monkeypatch.setattr(svc.research_document_repository, "get_document", lambda *_a, **_k: None)
    provider = _SupersedingProvider(db, error=error)
    return run(
        ["--max-tokens", "100000", "--max-jobs", "2"],
        settings=_settings(),
        session_factory=lambda: db,
        provider_factory=lambda _s: (provider, SPEC),
        service=svc,
    )


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (None, 0),
        (EmbeddingRateLimitError("429"), 0),
        (EmbeddingAuthError("401"), 1),
        (EmbeddingConfigurationError("bad"), 1),
    ],
    ids=["healthy", "rate-limit", "credentials", "configuration"],
)
def test_supersession_is_counted_and_does_not_hide_a_run_stopping_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception | None,
    expected: int,
) -> None:
    code = _worker(monkeypatch, error)
    output = capsys.readouterr()
    assert code == expected
    assert "superseded_jobs=1" in output.out
    assert "claim:" not in output.out + output.err
