"""A provider/specification mismatch that cannot be recorded stops the run
(Milestone 10D.2, Phase 2A.2B, F11). Session double and fake provider only."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError

from app.embeddings.budget import EmbeddingRunBudget
from app.embeddings.fake import FakeEmbeddingProvider
from app.embeddings.processor import JobOutcome, JobResult, ProcessorConfig, run_job
from app.scripts.run_document_embedding_worker import run
from app.services import document_embedding_service as svc

from .embedding_session_double import NOW, JobDb, sql_store
from .embedding_support import SPEC
from .test_embedding_database_failures import db_error
from .test_embedding_schema_preflight import _settings

NOT_RECORDED = "provider_spec_mismatch_not_recorded"


def _mismatched() -> FakeEmbeddingProvider:
    return FakeEmbeddingProvider(model_version="another-version")


def _run(monkeypatch: pytest.MonkeyPatch, db: JobDb, arrange: Any) -> JobResult:
    store = sql_store(monkeypatch, db)
    job = db.claim()
    arrange(db)
    provider = _mismatched()
    budget = EmbeddingRunBudget(max_tokens=1_000_000)
    config = ProcessorConfig(batch_size=2, max_attempts=3, clock=lambda: NOW)
    result = run_job(job, store=store, provider=provider, spec=SPEC, budget=budget, config=config)
    assert provider.call_count == 0 and budget.requests_made == 0
    return result


def test_a_recorded_mismatch_holds_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    db = JobDb()
    result = _run(monkeypatch, db, lambda _db: None)
    assert result.outcome is JobOutcome.HELD and result.abort_run is True
    assert result.note == "provider_spec_mismatch" and db.row.status == "held"


@pytest.mark.parametrize(
    ("name", "error"),
    [
        ("audit", RuntimeError("audit defect")),
        ("audit", db_error(IntegrityError, "23514")),
        ("execute", db_error()),
        ("audit", db_error()),
    ],
    ids=["defect", "constraint", "lock-query", "audit-write"],
)
def test_a_hold_that_cannot_be_saved_is_not_reported_as_held_or_failed(
    monkeypatch: pytest.MonkeyPatch, name: str, error: Exception
) -> None:
    db = JobDb()
    result = _run(monkeypatch, db, lambda session: session.fail.__setitem__(name, error))
    assert db.row.status == "processing" and db.row.hold_reason is None
    assert result.outcome is JobOutcome.UNRECORDED and result.note == NOT_RECORDED
    assert result.abort_run is True and result.hold_reason is None


@pytest.mark.parametrize("landed", [False, True])
def test_an_unknown_hold_commit_is_reported_as_unknown(
    monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    db = JobDb()
    result = _run(
        monkeypatch, db, lambda session: session.commit_script.append((db_error(), landed))
    )
    assert result.outcome is JobOutcome.UNRECORDED and result.note == NOT_RECORDED
    assert result.recording_error == "commit_outcome_unknown"
    assert db.row.status == ("held" if landed else "processing")


def test_a_superseded_mismatch_hold_still_ends_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    db = JobDb()
    result = _run(monkeypatch, db, lambda session: session.supersede())
    assert result.outcome.value == "superseded" and result.abort_run is True
    assert result.note == "provider_spec_mismatch" and db.row.status == "processing"


@pytest.mark.parametrize("saved", [True, False])
def test_the_worker_claims_once_and_reports_whether_the_hold_was_saved(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], saved: bool
) -> None:
    db = JobDb()
    sql_store(monkeypatch, db)
    monkeypatch.setattr(svc.embedding_schema_repository, "find_schema_problems", lambda _db: [])
    jobs = svc.document_embedding_job_repository
    monkeypatch.setattr(jobs, "reclaim_stale_processing", lambda *_a, **_k: [])
    monkeypatch.setattr(svc.research_document_repository, "get_document", lambda *_a, **_k: None)
    claims: list[str] = []
    original = jobs.claim_next_pending

    def claim(*args: Any, **kwargs: Any) -> Any:
        claims.append("claim")
        return original(*args, **kwargs)

    monkeypatch.setattr(jobs, "claim_next_pending", claim)
    if not saved:
        monkeypatch.setattr(
            svc.audit_repository,
            "create_event",
            lambda _db, event: _fail_hold_audit(event),
        )
    provider = _mismatched()

    code = run(
        ["--max-tokens", "100", "--max-jobs", "3"],
        settings=_settings(),
        session_factory=lambda: db,
        provider_factory=lambda _s: (provider, SPEC),
        service=svc,
    )

    output = capsys.readouterr()
    assert code == 1 and claims == ["claim"] and provider.call_count == 0
    assert ("operator hold" in output.out) is saved
    assert ("could not be saved" in output.err) is not saved


def _fail_hold_audit(event: Any) -> None:
    if event.entity_table == "document_embedding_job":
        raise RuntimeError("audit down")
