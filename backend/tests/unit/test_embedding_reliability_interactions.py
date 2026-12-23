"""The Phase 2A.2B corrections together, through the real worker, service,
processor and job repository. Session double and fake provider only."""

from __future__ import annotations

from typing import Any

import pytest

from app.embeddings.budget import EmbeddingRunBudget
from app.embeddings.dimensions import EmbeddingModelSpec
from app.embeddings.fake import FakeEmbeddingProvider
from app.scripts.run_document_embedding_worker import run
from app.services import document_embedding_service as svc

from .embedding_session_double import JobDb, sql_store
from .embedding_support import ELIGIBLE, SPEC
from .test_embedding_database_failures import db_error
from .test_embedding_job_ownership import _SupersedingProvider
from .test_embedding_schema_preflight import _settings


class _Lock:
    released = False

    def acquire(self) -> bool:
        return True

    def assert_held(self) -> None: ...

    def release(self) -> None:
        self.released = True


def _wire(monkeypatch: pytest.MonkeyPatch, db: JobDb) -> None:
    sql_store(monkeypatch, db)
    monkeypatch.setattr(svc.PUBLIC_ALLOWLIST_SCOPE.__class__, "evaluate", lambda *_: ELIGIBLE)
    monkeypatch.setattr(svc.embedding_schema_repository, "find_schema_problems", lambda _db: [])
    jobs = svc.document_embedding_job_repository
    monkeypatch.setattr(jobs, "reclaim_stale_processing", lambda *_a, **_k: [])
    monkeypatch.setattr(svc.research_document_repository, "get_document", lambda *_a, **_k: None)


def _work(db: JobDb, provider: Any) -> int:
    return run(
        ["--max-tokens", "100000", "--max-jobs", "3"],
        settings=_settings(),
        session_factory=lambda: db,
        provider_factory=lambda _s: (provider, SPEC),
        service=svc,
    )


@pytest.mark.parametrize("unknown", [True, False])
def test_spend_is_reported_after_a_database_failure_and_nothing_is_resent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unknown: bool
) -> None:
    db = JobDb()
    _wire(monkeypatch, db)
    provider = FakeEmbeddingProvider()
    if unknown:
        # Start audit, recovery and claim commit; then the call log commit.
        db.commit_script = [None, None, None, (db_error(), True)]
    else:
        db.fail["upsert"] = db_error()

    code = _work(db, provider)

    output = capsys.readouterr()
    assert code == 1 and provider.call_count == 1
    assert "requests=1" in output.out and "tokens_used=0 " not in output.out
    assert "outcome=unrecorded" in output.out
    assert ("may or may not have been saved" in output.err) is unknown
    assert db.row.status == "processing"


def test_a_superseded_job_does_not_publish_or_end_an_otherwise_healthy_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = JobDb()
    _wire(monkeypatch, db)
    provider = _SupersedingProvider(db)

    code = _work(db, provider)

    output = capsys.readouterr()
    assert code == 0 and db.published == []
    assert "outcome=superseded" in output.out and "requests=1" in output.out
    assert "nothing to do" in output.out  # the replacement's job was not claimed again
    assert db.row.status == "processing"


# --- Phase 2A.2B.1 (supplemental: written after the corrections) -----------------


def test_unknown_usage_stays_charged_when_saving_the_vectors_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = JobDb()
    _wire(monkeypatch, db)
    db.fail["upsert"] = db_error()
    provider = FakeEmbeddingProvider(report_usage=False)

    assert _work(db, provider) == 1

    out = capsys.readouterr().out
    used = out.split("tokens_used=")[-1].split()[0]
    assert provider.call_count == 1 and int(used) > 0
    assert f"unconfirmed_tokens={used}" in out


@pytest.mark.parametrize("failures", [1, 2])
def test_uncertain_usage_counts_against_the_limit_of_later_batches(failures: int) -> None:
    budget = EmbeddingRunBudget(max_tokens=100)
    for _ in range(failures):
        budget.record(tokens=40, cost_usd=None, estimated=True)
    assert budget.unconfirmed_tokens == 40 * failures
    assert budget.check(estimated_tokens=40, estimated_cost_usd=None).allowed is (failures == 1)


def test_the_worker_lock_is_released_when_a_database_failure_ends_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = JobDb()
    _wire(monkeypatch, db)
    monkeypatch.setattr(
        svc.document_embedding_job_repository,
        "claim_next_pending",
        lambda *_a, **_k: (_ for _ in ()).throw(db_error()),
    )
    lock = _Lock()
    spec = EmbeddingModelSpec("openai", SPEC.model_id, SPEC.model_version, SPEC.dimension)
    provider = FakeEmbeddingProvider(provider_name="openai")

    code = run(
        ["--max-tokens", "100"],
        settings=_settings(),
        session_factory=lambda: db,
        provider_factory=lambda _s: (provider, spec),
        service=svc,
        lock_factory=lambda *_: lock,
    )

    assert code == 1 and lock.released and provider.call_count == 0
