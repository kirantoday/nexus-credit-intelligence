"""Worker lifecycle regressions (Milestone 10D.2, Phase 2A.1): rate limits at
the attempt cap, the scope of stale recovery, and the database transaction
around provider calls. Session, repository, lock and provider doubles only: no
database, no network, nothing sleeps. These prove the Python control flow and
the generated predicates, not what PostgreSQL does with them."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.embeddings.budget import EmbeddingRunBudget
from app.embeddings.dimensions import EMBEDDING_COLUMN_DIMENSION, EmbeddingModelSpec
from app.embeddings.errors import (
    EmbeddingAuthError,
    EmbeddingRateLimitError,
    EmbeddingTransientError,
)
from app.embeddings.fake import FakeEmbeddingProvider
from app.embeddings.processor import (
    JobContext,
    JobOutcome,
    JobResult,
    ProcessorConfig,
    process_job,
    run_job,
)
from app.embeddings.scheduling import MAX_AUTOMATIC_DELAY_SECONDS
from app.models.document_embedding_job import DocumentEmbeddingJob as JobModel
from app.retrieval.eligibility import EligibilityDecision
from app.scripts.run_document_embedding_worker import run
from app.services import document_embedding_service as svc

from .embedding_support import (
    ELIGIBLE,
    NOT_APPROVED,
    SPEC,
    InMemoryJobStore,
    make_chunks,
    make_job,
)

NOW = datetime(2026, 11, 2, 12, 0, 0, tzinfo=UTC)
MAX_ATTEMPTS = 3
STALE_AFTER = 900


def _config(batch_size: int = 2) -> ProcessorConfig:
    return ProcessorConfig(
        batch_size=batch_size, max_attempts=MAX_ATTEMPTS, clock=lambda: NOW, jitter=lambda: 0.0
    )


def _run_job(
    store: Any, provider: Any, *, attempt: int, job: JobContext | None = None
) -> JobResult:
    return process_job(
        job or make_job(attempt_count=attempt),
        store=store,
        provider=provider,
        spec=SPEC,
        budget=EmbeddingRunBudget(max_tokens=1_000_000),
        config=_config(),
    )


def _rate_limited(seconds: float | None) -> FakeEmbeddingProvider:
    provider = FakeEmbeddingProvider()
    provider.fail_next(EmbeddingRateLimitError("429", retry_after_seconds=seconds))
    return provider


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        environment="test",
        embeddings_enabled=True,
        embedding_provider="fake",
        embedding_model_id=None,
        embedding_model_version=None,
        embedding_dimension=EMBEDDING_COLUMN_DIMENSION,
        embedding_batch_size=8,
        embedding_job_max_attempts=MAX_ATTEMPTS,
        embedding_stale_processing_after_seconds=STALE_AFTER,
    )


# --- 1. rate limit at the attempt cap ------------------------------------------------------------


@pytest.mark.parametrize("attempt", [1, MAX_ATTEMPTS])
def test_a_rate_limit_stops_the_run_on_an_earlier_and_on_the_final_attempt(attempt: int) -> None:
    store = InMemoryJobStore(chunks=make_chunks(2))
    result = _run_job(store, _rate_limited(3600), attempt=attempt)

    assert result.abort_run is True
    assert result.retry_after_seconds == 3600
    assert [c.success for c in store.calls] == [False]  # the request is still accounted
    if attempt < MAX_ATTEMPTS:
        assert result.outcome is JobOutcome.REQUEUED
        assert store.requeues[0]["provider_wide"] is True
        assert store.requeues[0]["retry_not_before"] == NOW + timedelta(seconds=3600)
    else:
        assert result.outcome is JobOutcome.FAILED  # exhaustion stays terminal
        assert store.requeues == [] and store.holds == []
        assert store.failures[0]["classification"] == "transient"


@pytest.mark.parametrize(
    "seconds", [None, -1.0, float("nan"), float("inf"), MAX_AUTOMATIC_DELAY_SECONDS + 1]
)
def test_any_vendor_delay_value_still_stops_the_run_at_the_cap(seconds: float | None) -> None:
    store = InMemoryJobStore(chunks=make_chunks(2))
    result = _run_job(store, _rate_limited(seconds), attempt=MAX_ATTEMPTS)
    assert result.outcome is JobOutcome.FAILED and result.abort_run is True
    assert store.requeues == [] and store.holds == []


def test_an_ordinary_transient_failure_at_the_cap_does_not_stop_the_run() -> None:
    provider = FakeEmbeddingProvider()
    provider.fail_next(EmbeddingTransientError("net"))
    result = _run_job(InMemoryJobStore(chunks=make_chunks(2)), provider, attempt=MAX_ATTEMPTS)
    assert result.outcome is JobOutcome.FAILED and result.abort_run is False


class _QuietDb:
    new: tuple[()] = ()
    dirty: tuple[()] = ()
    deleted: tuple[()] = ()

    def in_transaction(self) -> bool:
        return False

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


class _QueueService:
    """Runs the real processor over a queue of in-memory jobs."""

    def __init__(self, provider: FakeEmbeddingProvider) -> None:
        self.provider = provider
        self.queue = [InMemoryJobStore(chunks=make_chunks(2)) for _ in range(2)]
        self.claimed = 0

    def policy_observation(self, *_: Any, **__: Any) -> None:
        return None

    def verify_worker_schema(self, *_: Any) -> None: ...

    def record_worker_started(self, *_: Any, **__: Any) -> None: ...

    def reclaim_stale_jobs(self, *_: Any, **__: Any) -> list[Any]:
        return []

    def process_next_job(self, *_: Any, **__: Any) -> JobResult:
        store = self.queue[self.claimed]
        self.claimed += 1
        return _run_job(store, self.provider, attempt=MAX_ATTEMPTS)


def test_no_later_queued_job_reaches_the_provider_after_a_final_attempt_rate_limit() -> None:
    provider = _rate_limited(3600)
    service = _QueueService(provider)
    code = run(
        ["--max-tokens", "100000", "--max-jobs", "2"],
        settings=_settings(),
        session_factory=_QuietDb,
        service=service,
    )
    assert code == 0
    assert service.claimed == 1
    assert provider.call_count == 1


# --- 2. stale recovery is limited to the queue this worker owns -----------------------------------

OWNED_MODEL = "text-embedding-3-large"


def _row(provider: str, model: str, *, age: float, attempts: int = 1) -> JobModel:
    return JobModel(
        id=uuid.uuid4(),
        research_document_id=uuid.uuid4(),
        document_extraction_id=uuid.uuid4(),
        embedding_provider=provider,
        embedding_model=model,
        embedding_model_version="v1",
        dimension=EMBEDDING_COLUMN_DIMENSION,
        status="processing",
        attempt_count=attempts,
        chunks_embedded=0,
        chunks_replaced=0,
        provider_wide=False,
        started_at=NOW - timedelta(seconds=age),
        created_at=NOW - timedelta(days=1),
    )


class _PredicateDb(_QuietDb):
    """Applies the statement's own WHERE clauses (column <op> value, ANDed) to
    in-memory rows, so an unscoped query really does select foreign rows."""

    def __init__(self, rows: list[JobModel]) -> None:
        self.rows = rows

    def execute(self, statement: Any) -> Any:
        clauses = list(statement.whereclause.clauses)
        matched = [
            row
            for row in self.rows
            if all(c.operator(getattr(row, c.left.key), c.right.value) for c in clauses)
        ]
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: matched))

    def flush(self) -> None: ...

    def refresh(self, _row: Any) -> None: ...


class _HeldLock:
    def acquire(self) -> bool:
        return True

    def assert_held(self) -> None: ...

    def release(self) -> None: ...


def _recover(monkeypatch: pytest.MonkeyPatch, rows: list[JobModel], provider_name: str) -> None:
    """One real worker start-up (worker -> service -> repository) with nothing
    to claim."""
    original = svc.reclaim_stale_jobs

    def at_fixed_time(db: Any, **kwargs: Any) -> Any:
        return original(db, clock=lambda: NOW, jitter=lambda: 0.0, **kwargs)

    monkeypatch.setattr(svc, "reclaim_stale_jobs", at_fixed_time)
    monkeypatch.setattr(svc.embedding_schema_repository, "find_schema_problems", lambda _db: [])
    monkeypatch.setattr(svc.audit_repository, "create_event", lambda *_a, **_k: None)
    monkeypatch.setattr(
        svc.document_embedding_job_repository, "claim_next_pending", lambda *_a, **_k: None
    )
    provider_factory = None
    if provider_name != "fake":
        spec = EmbeddingModelSpec(provider_name, OWNED_MODEL, "v1", EMBEDDING_COLUMN_DIMENSION)
        provider_factory = lambda _s: (FakeEmbeddingProvider(), spec)  # noqa: E731
    code = run(
        ["--max-tokens", "100"],
        settings=_settings(),
        session_factory=lambda: _PredicateDb(rows),
        provider_factory=provider_factory,
        service=svc,
        lock_factory=lambda _settings, _spec: _HeldLock(),
    )
    assert code == 0


def test_a_locked_worker_recovers_only_its_own_provider_and_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale = _row("openai", OWNED_MODEL, age=3600)
    exhausted = _row("openai", OWNED_MODEL, age=3600, attempts=MAX_ATTEMPTS)
    older_version = _row("openai", OWNED_MODEL, age=3600)
    older_version.embedding_model_version = "v0"  # same lock, so still owned
    fresh = _row("openai", OWNED_MODEL, age=STALE_AFTER - 1)
    boundary = _row("openai", OWNED_MODEL, age=STALE_AFTER)
    other_model = _row("openai", "other-model", age=3600)
    other_provider = _row("fake", OWNED_MODEL, age=3600)

    _recover(
        monkeypatch,
        [stale, exhausted, older_version, fresh, boundary, other_model, other_provider],
        "openai",
    )

    assert stale.status == "pending" and stale.retry_not_before == NOW + timedelta(seconds=30)
    assert stale.attempt_count == 1
    assert older_version.status == "pending"
    assert exhausted.status == "failed"
    assert fresh.status == boundary.status == "processing"  # exactly at the threshold: not stale
    assert other_model.status == other_provider.status == "processing"


def test_a_lockless_fake_worker_never_recovers_a_real_provider_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = _row("openai", OWNED_MODEL, age=3600)
    own = _row("fake", "fake-embedding", age=3600)
    _recover(monkeypatch, [real, own], "fake")
    assert real.status == "processing"
    assert own.status == "pending"


# --- 3. no database transaction is open while the provider is called ----------------------------


class _TxDb:
    """Mirrors Session autobegin: any statement or add opens a transaction."""

    def __init__(self) -> None:
        self.open = False
        self.pending_writes = 0
        self.discarded_writes = 0
        self.log: list[str] = []

    def in_transaction(self) -> bool:
        return self.open

    def close(self) -> None: ...

    def execute(self, *_: Any) -> None:
        self.open = True

    def add(self) -> None:
        self.open = True
        self.pending_writes += 1

    new: tuple[()] = ()
    dirty: tuple[()] = ()
    deleted: tuple[()] = ()

    def commit(self) -> None:
        self.log.append("commit")
        self.open, self.pending_writes = False, 0

    def rollback(self) -> None:
        self.log.append("rollback")
        self.discarded_writes += self.pending_writes
        self.open, self.pending_writes = False, 0


class _ObservingProvider(FakeEmbeddingProvider):
    db: _TxDb
    open_during_call: list[bool]

    def embed_documents(self, texts: Any) -> Any:
        self.open_during_call.append(self.db.open)
        self.db.log.append("provider")
        return super().embed_documents(texts)


def _sql_store(
    monkeypatch: pytest.MonkeyPatch,
    db: _TxDb,
    *,
    decision: EligibilityDecision = ELIGIBLE,
    persist_fails: bool = False,
) -> svc.SqlJobStore:
    """The production `SqlJobStore` with its repositories replaced."""

    def read(value: Any) -> Any:
        def fake(session: _TxDb, *_: Any, **__: Any) -> Any:
            session.execute()
            return value

        return fake

    def write(session: _TxDb, *_: Any, **__: Any) -> None:
        session.add()

    def upsert(session: _TxDb, *, items: Any, **_: Any) -> Any:
        session.add()
        if persist_fails:
            raise RuntimeError("write failed")
        return SimpleNamespace(inserted=len(items), replaced=0, unchanged=0)

    chunks = [
        SimpleNamespace(id=c.chunk_id, chunk_index=c.chunk_index, section_path=None, content="x")
        for c in make_chunks(4)
    ]
    jobs = svc.document_embedding_job_repository
    monkeypatch.setattr(
        svc.public_document_approval_repository, "load_eligibility_facts", read(None)
    )
    monkeypatch.setattr(svc.document_chunk_repository, "list_for_extraction", read(chunks))
    monkeypatch.setattr(
        svc.document_chunk_embedding_repository, "get_fingerprints_for_extraction", read({})
    )
    monkeypatch.setattr(svc.document_chunk_embedding_repository, "upsert_batch", upsert)
    monkeypatch.setattr(svc.embedding_call_log_repository, "create_call_log", write)
    for name in (
        "lock_owned_job",
        "add_progress",
        "mark_completed",
        "mark_failed",
        "requeue_pending",
    ):
        monkeypatch.setattr(jobs, name, write)
    monkeypatch.setattr(jobs, "verify_claim", read(None))
    monkeypatch.setattr(svc.SqlJobStore, "_ensure_job_provenance", lambda *_: uuid.uuid4())
    scope = SimpleNamespace(name="test", evaluate=lambda _facts: decision)
    return svc.SqlJobStore(db, scope=scope)  # type: ignore[arg-type]


def _observed(db: _TxDb, provider: _ObservingProvider) -> _ObservingProvider:
    provider.db, provider.open_during_call = db, []
    return provider


@pytest.mark.parametrize("case", ["success", "provider_failure", "persistence_failure"])
def test_no_transaction_is_open_when_the_provider_is_called(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    db = _TxDb()
    provider = _observed(db, _ObservingProvider())
    if case == "provider_failure":
        provider.fail_next(EmbeddingTransientError("net"))
    store = _sql_store(monkeypatch, db, persist_fails=case == "persistence_failure")

    result = _run_job(store, provider, attempt=1)

    expected = JobOutcome.COMPLETED if case == "success" else JobOutcome.REQUEUED
    assert result.outcome is expected
    assert provider.open_during_call == [False] * (2 if case == "success" else 1)
    assert db.log[db.log.index("provider") - 1] == "rollback"  # the read is ended, not committed
    if case != "persistence_failure":
        assert db.discarded_writes == 0
    assert db.open is False


def test_an_ineligible_document_sends_nothing_and_leaves_no_read_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _TxDb()
    provider = _observed(db, _ObservingProvider())
    store = _sql_store(monkeypatch, db, decision=NOT_APPROVED)
    monkeypatch.setattr(
        svc.document_embedding_job_repository, "mark_blocked", lambda s, *_a, **_k: s.add()
    )
    result = _run_job(store, provider, attempt=1)
    assert result.outcome is JobOutcome.BLOCKED_INELIGIBLE
    assert provider.open_during_call == [] and db.discarded_writes == 0


def test_a_failing_eligibility_read_does_not_leave_a_transaction_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _TxDb()
    store = _sql_store(monkeypatch, db)

    def broken(session: _TxDb, **_: Any) -> None:
        session.execute()
        raise RuntimeError("read failed")

    monkeypatch.setattr(svc.public_document_approval_repository, "load_eligibility_facts", broken)
    with pytest.raises(RuntimeError, match="read failed"):
        store.check_eligibility(make_job())
    assert db.open is False


def test_the_spec_used_by_these_tests_matches_the_fake_provider() -> None:
    assert FakeEmbeddingProvider().model_id == SPEC.model_id


# --- 4. a provider signal survives a failure to record it -----------------------------------------


class _BrokenStore(InMemoryJobStore):
    """Fails the named writes, `once` or `always`, like a lost database."""

    def __init__(self, failing: tuple[str, ...], *, persistent: bool) -> None:
        super().__init__(chunks=make_chunks(2))
        self.failing, self.persistent = failing, persistent
        self.attempted: list[str] = []

    def _write(self, name: str) -> None:
        first = not any(n in self.failing for n in self.attempted)
        self.attempted.append(name)
        if name in self.failing and (self.persistent or first):
            raise ConnectionError("SECRET-DRIVER-DETAIL")

    def record_call(self, job: Any, **kwargs: Any) -> None:
        self._write("record_call")
        super().record_call(job, **kwargs)

    def requeue(self, job: Any, **kwargs: Any) -> None:
        self._write("requeue")
        super().requeue(job, **kwargs)

    def mark_failed(self, job: Any, **kwargs: Any) -> None:
        self._write("mark_failed")
        super().mark_failed(job, **kwargs)

    def hold(self, job: Any, **kwargs: Any) -> None:
        self._write("hold")
        super().hold(job, **kwargs)


class _BrokenQueue(_QueueService):
    def __init__(
        self, provider: FakeEmbeddingProvider, store: _BrokenStore, *, attempt: int
    ) -> None:
        super().__init__(provider)
        self.queue = [store, InMemoryJobStore(chunks=make_chunks(2))]
        self.attempt = attempt
        self.budget = EmbeddingRunBudget(max_tokens=1_000_000)
        self.results: list[JobResult] = []

    def process_next_job(self, *_: Any, **__: Any) -> JobResult:
        store = self.queue[self.claimed]
        self.claimed += 1
        result = run_job(
            make_job(attempt_count=self.attempt),
            store=store,
            provider=self.provider,
            spec=SPEC,
            budget=self.budget,
            config=_config(),
        )
        self.results.append(result)
        return result


def _worker(service: _BrokenQueue) -> int:
    return run(
        ["--max-tokens", "100000", "--max-jobs", "2"],
        settings=_settings(),
        session_factory=_QuietDb,
        service=service,
    )


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize(
    ("attempt", "failing"),
    [(1, "record_call"), (1, "requeue"), (MAX_ATTEMPTS, "record_call"), (3, "mark_failed")],
)
def test_a_rate_limit_still_stops_the_run_when_recording_it_fails(
    capsys: pytest.CaptureFixture[str], attempt: int, failing: str, persistent: bool
) -> None:
    store = _BrokenStore(
        (failing, "mark_failed", "requeue") if persistent else (failing,), persistent=persistent
    )  # "always" also breaks the fallback's writes
    provider = _rate_limited(3600)
    service = _BrokenQueue(provider, store, attempt=attempt)

    code = _worker(service)

    assert code == 1  # an operational failure, not a clean run
    assert service.claimed == 1 and provider.call_count == 1
    assert store.attempted[-1] == failing  # no further write on the broken session
    assert store.requeues == [] and store.failures == [] and len(store.calls) <= 1
    result = service.results[0]
    assert result.outcome.value == "unrecorded" and result.abort_run is True
    assert result.retry_after_seconds == 3600
    assert service.budget.requests_made == 1  # counted once, even if the ledger write failed
    output = capsys.readouterr()
    assert "EmbeddingRateLimitError" in output.err and "ConnectionError" in output.err
    assert "SECRET-DRIVER-DETAIL" not in output.out + output.err


def test_a_credential_failure_also_stops_the_run_when_the_hold_cannot_be_saved() -> None:
    store = _BrokenStore(("hold",), persistent=False)
    provider = FakeEmbeddingProvider()
    provider.fail_next(EmbeddingAuthError("401"))
    service = _BrokenQueue(provider, store, attempt=1)
    assert _worker(service) == 1
    assert service.claimed == 1 and provider.call_count == 1
    assert store.failures == []  # a hold must not turn into a terminal failure


def test_an_ordinary_transient_error_keeps_the_existing_fallback() -> None:
    store = _BrokenStore(("requeue",), persistent=False)
    provider = FakeEmbeddingProvider()
    provider.fail_next(EmbeddingTransientError("net"))
    result = run_job(
        make_job(attempt_count=1),
        store=store,
        provider=provider,
        spec=SPEC,
        budget=EmbeddingRunBudget(max_tokens=1_000_000),
        config=_config(),
    )
    assert result.abort_run is False and store.attempted[-1] in {"requeue", "mark_failed"}


# --- 5. caller-owned work is neither committed nor discarded --------------------------------------


class _OwnedDb:
    """A session that already holds the caller's work."""

    def __init__(self, kind: str) -> None:
        self.new = ["row"] if kind == "pending" else []
        self.dirty = ["row"] if kind == "dirty" else []
        self.deleted = ["row"] if kind == "deleted" else []
        self.flushed = kind == "flushed"
        self.log: list[str] = []

    def in_transaction(self) -> bool:
        return True  # add, change, delete and flush all autobegin

    def work_retained(self) -> bool:
        return bool(self.new or self.dirty or self.deleted or self.flushed)

    def execute(self, *_: Any) -> None:
        self.log.append("execute")

    def commit(self) -> None:
        self.log.append("commit")
        self.new, self.dirty, self.deleted, self.flushed = [], [], [], False

    def rollback(self) -> None:
        self.log.append("rollback")
        self.new, self.dirty, self.deleted, self.flushed = [], [], [], False


@pytest.mark.parametrize("kind", ["pending", "dirty", "deleted"])
def test_the_eligibility_check_refuses_a_session_with_unflushed_caller_work(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    store = _sql_store(monkeypatch, _TxDb())
    db = _OwnedDb(kind)
    store._db = db  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="uncommitted"):
        store.check_eligibility(make_job())
    assert db.work_retained() and db.log == []


@pytest.mark.parametrize("kind", ["pending", "dirty", "deleted"])
def test_the_refusal_is_not_handled_by_writing_on_the_same_session(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    store = _sql_store(monkeypatch, _TxDb())
    db = _OwnedDb(kind)
    store._db = db  # type: ignore[assignment]
    provider = FakeEmbeddingProvider()
    with pytest.raises(RuntimeError, match="uncommitted"):
        run_job(
            make_job(),
            store=store,
            provider=provider,
            spec=SPEC,
            budget=EmbeddingRunBudget(max_tokens=1_000_000),
            config=_config(),
        )
    assert db.work_retained() and db.log == [] and provider.call_count == 0


@pytest.mark.parametrize("kind", ["pending", "dirty", "deleted", "flushed"])
def test_processing_refuses_to_start_on_a_session_with_caller_work(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    claims: list[str] = []
    monkeypatch.setattr(
        svc.document_embedding_job_repository,
        "claim_next_pending",
        lambda *_a, **_k: claims.append("claim"),
    )
    db = _OwnedDb(kind)
    with pytest.raises(RuntimeError, match="uncommitted"):
        svc.process_next_job(
            db,  # type: ignore[arg-type]
            provider=FakeEmbeddingProvider(),
            spec=SPEC,
            budget=EmbeddingRunBudget(max_tokens=10),
            config=_config(),
        )
    assert claims == [] and db.work_retained() and db.log == []


def test_direct_eligibility_checks_cannot_see_already_flushed_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A documented limit, not a guarantee: after a flush the collections are
    empty, so only the `process_next_job` entry check can protect this case."""
    store = _sql_store(monkeypatch, _TxDb())
    db = _OwnedDb("flushed")
    store._db = db  # type: ignore[assignment]
    monkeypatch.setattr(
        svc.public_document_approval_repository, "load_eligibility_facts", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        svc.document_embedding_job_repository, "verify_claim", lambda *_a, **_k: None
    )
    store.check_eligibility(make_job())
    assert db.log == ["rollback"]


def test_a_normal_multi_job_run_leaves_the_session_clean_between_jobs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The entry check must not fire in ordinary operation: worker, service,
    processor and store run for two jobs of two batches each."""
    db = _TxDb()
    _sql_store(monkeypatch, db)  # replaces the chunk, vector, ledger and job writes
    jobs = [
        SimpleNamespace(
            id=uuid.uuid4(),
            research_document_id=uuid.uuid4(),
            document_extraction_id=uuid.uuid4(),
            attempt_count=1,
            status_note="claim:synthetic",
        )
        for _ in range(2)
    ]

    def claim(session: _TxDb, **_: Any) -> Any:
        session.execute()
        return jobs.pop(0) if jobs else None

    def get_document(session: _TxDb, *_: Any) -> Any:
        session.execute()
        return SimpleNamespace(title="Synthetic")

    def reclaim(session: _TxDb, **_: Any) -> list[Any]:
        session.execute()
        return []

    repo = svc.document_embedding_job_repository
    monkeypatch.setattr(svc.embedding_schema_repository, "find_schema_problems", lambda _db: [])
    monkeypatch.setattr(repo, "claim_next_pending", claim)
    monkeypatch.setattr(repo, "reclaim_stale_processing", reclaim)
    monkeypatch.setattr(svc.research_document_repository, "get_document", get_document)
    monkeypatch.setattr(svc.audit_repository, "create_event", lambda s, *_: s.add())
    monkeypatch.setattr(
        svc.public_document_approval_repository, "load_eligibility_facts", lambda s, **_: None
    )
    monkeypatch.setattr(svc.PUBLIC_ALLOWLIST_SCOPE.__class__, "evaluate", lambda *_: ELIGIBLE)
    settings = _settings()
    settings.embedding_batch_size = 2

    code = run(
        ["--max-tokens", "100000", "--max-jobs", "3"],
        settings=settings,
        session_factory=lambda: db,
        service=svc,
    )

    assert code == 0
    assert capsys.readouterr().out.count("outcome=completed") == 2
    assert db.discarded_writes == 0 and db.open is False
