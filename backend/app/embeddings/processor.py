"""Embedding job execution logic (Milestone 10D.2, ADR-021).

Pure orchestration of one *already claimed* job against a `JobStore` port:
eligibility -> fingerprint diff -> budgeted, batched provider calls ->
validated, transactional persistence. It contains every behavior the
milestone's correctness depends on (idempotency, safe replacement, bounded
retries, budget stops, ineligible-before-send), and imports nothing beyond
the standard library and sibling pure modules, so it is testable with an
in-memory store and the deterministic fake provider.

`app.services.document_embedding_service.SqlJobStore` is the production
adapter. Unit tests against an in-memory store prove this *logic*; they do
not prove the SQL (the upsert, the claim query, the CHECK constraints) —
that is what the gated integration tests are for.

**Behavior contract** (each point has a test):

- *Unchanged content, repeated runs*: a chunk whose stored fingerprint
  already equals the freshly computed one is skipped — no provider call.
- *Changed title/section/template or model version*: the fingerprint
  differs. Under the same model key the stored row is **replaced in place,
  in one statement, only after the new vector exists and validates**; a
  failure at any earlier point leaves the previous vector untouched. A new
  model version is a different unique key, so its vectors are inserted
  alongside the old ones, which are never deleted here.
- *Partial completion*: each batch is persisted and committed on its own.
  A later failure leaves earlier batches in place, and the retry's
  fingerprint diff naturally skips them.
- *Provider failure*: nothing is persisted for that batch; the failed call
  is recorded in the ledger; the job is requeued if the error is transient
  and attempts remain, otherwise failed.
- *Persistence failure after a successful call*: the spend is recorded in
  the ledger **before** persistence is attempted, so a rollback cannot hide
  cost; the retry re-sends that batch (and pays again, visibly).
- *Database failure*: an unavailable database, or a commit whose outcome is
  unknown, is not an attempt that failed. Nothing more is written or sent and
  the run ends (`unrecorded`). Only a rejected *vector* write keeps the bounded
  retry; a rejected bookkeeping write also ends the run. The run budget counts
  each request before any database write.
- *Eligibility*: checked before any work and again immediately before every
  provider call. Ineligible work is blocked, never failed, never retried.
- *Budget*: checked before every call; exhausting it requeues the job
  without consuming an attempt.
- *Concurrent workers*: the claim guarantees one worker per job in the
  normal case. If a job is recovered and claimed again, the older claim can no
  longer change it or publish vectors: the store refuses the write and the
  result is `superseded`. Its provider spend still counts and is still logged.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from app.core.types import EmbeddingInputType
from app.embeddings.base import EmbeddingProvider
from app.embeddings.budget import EmbeddingRunBudget
from app.embeddings.dimensions import EmbeddingModelSpec, validate_result
from app.embeddings.errors import (
    EmbeddingAuthError,
    EmbeddingConfigurationError,
    EmbeddingDimensionMismatchError,
    EmbeddingError,
    EmbeddingJobSupersededError,
    EmbeddingOwnershipLostError,
    EmbeddingPersistenceError,
    EmbeddingRateLimitError,
    EmbeddingStoreError,
    classify,
    safe_summary,
)
from app.embeddings.fingerprint import build_embedding_input, compute_fingerprint, estimate_tokens
from app.embeddings.pricing import estimate_cost_usd
from app.embeddings.scheduling import (
    HOLD_PROVIDER_CONFIGURATION,
    HOLD_PROVIDER_CREDENTIALS_OR_QUOTA,
    HOLD_PROVIDER_SPEC_MISMATCH,
    Clock,
    Jitter,
    plan_rate_limit_retry,
    plan_transient_retry,
    utc_now,
)
from app.retrieval.eligibility import EligibilityDecision

_PendingItem = tuple["ChunkToEmbed", str, str]


@dataclass(frozen=True, slots=True)
class JobContext:
    job_id: UUID
    research_document_id: UUID
    document_extraction_id: UUID
    document_title: str
    attempt_count: int
    # Identifies this claim; every write to the job or its vectors requires it.
    # Kept out of `repr` so it does not reach logs.
    claim_token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ChunkToEmbed:
    chunk_id: UUID
    chunk_index: int
    section_path: str | None
    content: str


@dataclass(frozen=True, slots=True)
class PersistItem:
    chunk_id: UUID
    fingerprint: str
    vector: list[float]


@dataclass(frozen=True, slots=True)
class PersistCounts:
    inserted: int
    replaced: int
    unchanged: int


class JobStore(Protocol):
    """Everything the processor needs from persistence. Every method that
    writes commits its own unit of work. Writes to the job or its vectors raise
    `EmbeddingJobSupersededError`, changing nothing, once the claim is lost."""

    def check_eligibility(self, job: JobContext) -> EligibilityDecision: ...

    def list_chunks(self, job: JobContext) -> list[ChunkToEmbed]: ...

    def existing_fingerprints(self, job: JobContext, spec: EmbeddingModelSpec) -> dict[UUID, str]:
        """chunk_id -> stored fingerprint, for this job's chunks under
        `spec`'s (model, version) key."""
        ...

    def record_call(
        self,
        job: JobContext,
        *,
        spec: EmbeddingModelSpec,
        purpose: EmbeddingInputType,
        batch_size: int,
        input_tokens: int | None,
        estimated_cost_usd: float | None,
        latency_ms: int,
        success: bool,
        error_classification: str | None,
    ) -> None: ...

    def persist_batch(
        self, job: JobContext, spec: EmbeddingModelSpec, items: Sequence[PersistItem]
    ) -> PersistCounts: ...

    def mark_completed(self, job: JobContext, *, chunk_total: int) -> None: ...

    def requeue(
        self,
        job: JobContext,
        *,
        error_classification: str | None,
        error_message: str | None,
        note: str,
        refund_attempt: bool,
        retry_not_before: datetime | None = None,
        provider_wide: bool = False,
    ) -> None: ...

    def hold(
        self,
        job: JobContext,
        *,
        reason: str,
        provider_wide: bool,
        error_classification: str | None,
        error_message: str | None,
        refund_attempt: bool,
    ) -> None:
        """Operator hold: never claimable until explicitly released."""
        ...

    def mark_failed(
        self, job: JobContext, *, error_classification: str, error_message: str
    ) -> None: ...

    def mark_blocked(self, job: JobContext, *, reason: str) -> None: ...


class JobOutcome(StrEnum):
    COMPLETED = "completed"
    REQUEUED = "requeued"
    FAILED = "failed"
    BLOCKED_INELIGIBLE = "blocked_ineligible"
    HELD = "held"
    # A run-stopping provider signal whose disposition could not be saved. Not a
    # job status: the row is left as it was (normally `processing`).
    UNRECORDED = "unrecorded"
    # Another claim owns the job now. Not a job status: nothing was written.
    SUPERSEDED = "superseded"


class SessionOwnershipError(RuntimeError):
    """The database session holds work this job does not own. A programming
    error: it is never handled by writing on that session, which would commit
    or discard the caller's work."""


# Provider failures after which no further request may be sent in this run.
_RUN_STOPPING_ERRORS = (
    EmbeddingRateLimitError,
    EmbeddingAuthError,
    EmbeddingConfigurationError,
    EmbeddingOwnershipLostError,
)


@dataclass(frozen=True, slots=True)
class ProcessorConfig:
    batch_size: int
    max_attempts: int
    # Injected so retry timing is deterministic in tests; production uses the
    # real UTC clock and `random.random` (jitter in [0, 1)).
    clock: Clock = field(default=utc_now)
    jitter: Jitter = field(default=random.random)


@dataclass(frozen=True, slots=True)
class JobResult:
    outcome: JobOutcome
    embedded: int = 0
    replaced: int = 0
    unchanged: int = 0
    tokens_used: int = 0
    note: str | None = None
    # True when continuing to the next job in this run would be pointless or
    # harmful (bad credentials, bad configuration, vendor rate limit).
    abort_run: bool = False
    # The vendor's requested wait after a rate limit, in seconds, when it gave
    # a numeric `Retry-After`. Informational only: the job queue has no
    # "not before" field, so nothing durable enforces this delay.
    retry_after_seconds: float | None = None
    # When a requeue was scheduled (UTC), and why a job was held. Informational
    # copies of what was persisted.
    retry_not_before: datetime | None = None
    hold_reason: str | None = None
    # Set only for `UNRECORDED`: content-free names of the provider failure and
    # of the database failure that prevented saving it.
    provider_error: str | None = None
    recording_error: str | None = None


@dataclass(slots=True)
class _Progress:
    """What this attempt has done so far, kept when it ends early."""

    embedded: int = 0
    replaced: int = 0
    unchanged: int = 0
    tokens_used: int = 0


def _superseded(progress: _Progress, provider_error: BaseException | None = None) -> JobResult:
    """The job is no longer ours: write nothing to it. A vendor signal from
    this attempt still ends the run, and a credential, configuration or worker
    lock failure is still reported as one."""
    broken = isinstance(
        provider_error,
        EmbeddingAuthError | EmbeddingConfigurationError | EmbeddingOwnershipLostError,
    )
    return JobResult(
        JobOutcome.SUPERSEDED,
        embedded=progress.embedded,
        replaced=progress.replaced,
        unchanged=progress.unchanged,
        tokens_used=progress.tokens_used,
        note="superseded_after_provider_failure" if broken else "job_superseded",
        abort_run=isinstance(provider_error, _RUN_STOPPING_ERRORS),
        retry_after_seconds=getattr(provider_error, "retry_after_seconds", None),
    )


def process_job(
    job: JobContext,
    *,
    store: JobStore,
    provider: EmbeddingProvider,
    spec: EmbeddingModelSpec,
    budget: EmbeddingRunBudget,
    config: ProcessorConfig,
) -> JobResult:
    progress = _Progress()
    try:
        return _process(
            job,
            progress,
            store=store,
            provider=provider,
            spec=spec,
            budget=budget,
            config=config,
        )
    except EmbeddingJobSupersededError:
        return _superseded(progress)
    except EmbeddingStoreError as exc:
        # Includes a constraint rejecting Nexus's own bookkeeping: that is not a
        # defect in the document, and it would meet every later job too.
        return _database_failure(progress, exc)


def _database_failure(progress: _Progress, exc: EmbeddingStoreError) -> JobResult:
    """Nothing more is written and nothing is sent again: the job stays as it
    is for stale recovery, and the run ends."""
    return JobResult(
        JobOutcome.UNRECORDED,
        embedded=progress.embedded,
        replaced=progress.replaced,
        unchanged=progress.unchanged,
        tokens_used=progress.tokens_used,
        note="database_failure",
        abort_run=True,
        recording_error=exc.kind,
    )


def _process(
    job: JobContext,
    progress: _Progress,
    *,
    store: JobStore,
    provider: EmbeddingProvider,
    spec: EmbeddingModelSpec,
    budget: EmbeddingRunBudget,
    config: ProcessorConfig,
) -> JobResult:
    if (provider.provider_name, provider.model_id, provider.model_version, provider.dimension) != (
        spec.provider,
        spec.model_id,
        spec.model_version,
        spec.dimension,
    ):
        return _hold_mismatch(job, store)

    decision = store.check_eligibility(job)
    if not decision.eligible:
        store.mark_blocked(job, reason=decision.reason.value)
        return JobResult(JobOutcome.BLOCKED_INELIGIBLE, note=decision.reason.value)

    chunks = store.list_chunks(job)
    existing = store.existing_fingerprints(job, spec)

    pending: list[tuple[ChunkToEmbed, str, str]] = []

    for chunk in chunks:
        text = build_embedding_input(
            document_title=job.document_title,
            section_path=chunk.section_path,
            content=chunk.content,
        )
        fingerprint = compute_fingerprint(
            embedded_text=text,
            input_type=EmbeddingInputType.DOCUMENT,
            model_id=spec.model_id,
            model_version=spec.model_version,
            dimension=spec.dimension,
        )
        if existing.get(chunk.chunk_id) == fingerprint:
            progress.unchanged += 1
        else:
            pending.append((chunk, text, fingerprint))

    batch_size = max(1, min(config.batch_size, provider.max_batch_size))

    for batch in _plan_batches(pending, batch_size=batch_size, provider=provider):
        texts = [text for _chunk, text, _fp in batch]

        estimated_tokens = sum(estimate_tokens(t) for t in texts)
        budget_decision = budget.check(
            estimated_tokens=estimated_tokens,
            estimated_cost_usd=estimate_cost_usd(
                provider=spec.provider, model_id=spec.model_id, input_tokens=estimated_tokens
            ),
        )
        if not budget_decision.allowed:
            store.requeue(
                job,
                error_classification=None,
                error_message=None,
                note=f"budget_stop:{budget_decision.reason}",
                refund_attempt=True,
            )
            return JobResult(
                JobOutcome.REQUEUED,
                embedded=progress.embedded,
                replaced=progress.replaced,
                unchanged=progress.unchanged,
                tokens_used=progress.tokens_used,
                note=f"budget_stop:{budget_decision.reason}",
            )

        # Re-check immediately before text leaves the system: the document
        # may have been archived, reclassified, superseded, or had its
        # approval revoked since the claim (or since the previous batch).
        decision = store.check_eligibility(job)
        if not decision.eligible:
            store.mark_blocked(job, reason=decision.reason.value)
            return JobResult(
                JobOutcome.BLOCKED_INELIGIBLE,
                embedded=progress.embedded,
                replaced=progress.replaced,
                unchanged=progress.unchanged,
                tokens_used=progress.tokens_used,
                note=decision.reason.value,
            )

        started = time.monotonic()
        try:
            result = provider.embed_documents(texts)
        except Exception as exc:  # noqa: BLE001 - classified; message never persisted
            attempted, possibly_billed, reported = _request_exposure(exc)
            reported_cost = estimate_cost_usd(
                provider=spec.provider, model_id=spec.model_id, input_tokens=reported
            )
            if attempted:
                # A request was actually issued, so it counts as a request
                # against the run budget. Tokens: the vendor's count if known;
                # else the batch estimate if it may have been billed (a
                # timeout after sending, a dropped connection, any HTTP error,
                # a response rejected locally); else none (never delivered).
                # A local conservative counter, not a provider-enforced cap.
                # Counted before any database write, so a failing write cannot
                # lose it.
                if reported is not None:
                    budget.record(tokens=reported, cost_usd=reported_cost)
                    progress.tokens_used += reported
                elif possibly_billed:
                    budget.record(
                        estimated=True,
                        tokens=estimated_tokens,
                        cost_usd=estimate_cost_usd(
                            provider=spec.provider,
                            model_id=spec.model_id,
                            input_tokens=estimated_tokens,
                        ),
                    )
                else:
                    budget.record(tokens=0, cost_usd=None)
            try:
                # Persisted evidence: tokens are the vendor's own count when a
                # rejected response carried a valid one, otherwise unknown
                # (None). An estimate is never written as if it were actual.
                store.record_call(
                    job,
                    spec=spec,
                    purpose=EmbeddingInputType.DOCUMENT,
                    batch_size=len(texts),
                    input_tokens=reported,
                    estimated_cost_usd=reported_cost,
                    latency_ms=_elapsed_ms(started),
                    success=False,
                    error_classification=classify(exc),
                )
                return _failure(
                    job,
                    store,
                    config,
                    exc,
                    progress.embedded,
                    progress.replaced,
                    progress.unchanged,
                    progress.tokens_used,
                )
            except EmbeddingJobSupersededError:
                return _superseded(progress, exc)
            except Exception as recording:  # noqa: BLE001 - only the type name is kept
                stopping = isinstance(exc, _RUN_STOPPING_ERRORS)
                if not (stopping or isinstance(recording, EmbeddingStoreError)):
                    raise
                # Stop here. Writing again (the `run_job` backstop) would reuse
                # a session that just failed and could overwrite the provider's
                # signal with a database one.
                return JobResult(
                    JobOutcome.UNRECORDED,
                    embedded=progress.embedded,
                    replaced=progress.replaced,
                    unchanged=progress.unchanged,
                    tokens_used=progress.tokens_used,
                    note="disposition_not_recorded" if stopping else "database_failure",
                    abort_run=True,
                    retry_after_seconds=getattr(exc, "retry_after_seconds", None),
                    provider_error=type(exc).__name__,
                    recording_error=(
                        recording.kind
                        if isinstance(recording, EmbeddingStoreError)
                        else type(recording).__name__
                    ),
                )
        latency_ms = _elapsed_ms(started)

        used_tokens = result.input_tokens if result.input_tokens is not None else estimated_tokens
        cost = estimate_cost_usd(
            provider=spec.provider, model_id=spec.model_id, input_tokens=result.input_tokens
        )
        # The spend is real whether or not the response is usable or any
        # database write succeeds, so the run budget counts it before both.
        # Unknown usage still counts, at the estimate, against every ceiling;
        # the call log keeps it unknown.
        budget.record(
            tokens=used_tokens,
            cost_usd=estimate_cost_usd(
                provider=spec.provider, model_id=spec.model_id, input_tokens=used_tokens
            ),
            estimated=result.input_tokens is None,
        )
        progress.tokens_used += used_tokens
        store.record_call(
            job,
            spec=spec,
            purpose=EmbeddingInputType.DOCUMENT,
            batch_size=len(texts),
            input_tokens=result.input_tokens,
            estimated_cost_usd=cost,
            latency_ms=latency_ms,
            success=True,
            error_classification=None,
        )

        try:
            validate_result(result, spec=spec, expected_vectors=len(texts))
        except EmbeddingDimensionMismatchError as exc:
            return _failure(
                job,
                store,
                config,
                exc,
                progress.embedded,
                progress.replaced,
                progress.unchanged,
                progress.tokens_used,
            )

        try:
            counts = store.persist_batch(
                job,
                spec,
                [
                    PersistItem(chunk_id=chunk.chunk_id, fingerprint=fp, vector=vector)
                    for (chunk, _text, fp), vector in zip(batch, result.vectors, strict=True)
                ],
            )
        except EmbeddingJobSupersededError:
            raise
        except Exception as exc:  # noqa: BLE001 - replaced by a content-free transient error
            # A database that is down, or a commit that may have landed, is not
            # a failed attempt: nothing more may be written.
            if isinstance(exc, EmbeddingStoreError) and not exc.write_rejected:
                raise
            # The vectors already passed validation, so a storage failure
            # here is infrastructural and worth a bounded retry. The
            # original exception is deliberately dropped: driver messages
            # can echo statement parameters (document text, vectors).
            return _failure(
                job,
                store,
                config,
                EmbeddingPersistenceError("persisting a validated batch failed"),
                progress.embedded,
                progress.replaced,
                progress.unchanged,
                progress.tokens_used,
            )

        progress.embedded += counts.inserted
        progress.replaced += counts.replaced
        progress.unchanged += counts.unchanged

    store.mark_completed(job, chunk_total=len(chunks))
    return JobResult(
        JobOutcome.COMPLETED,
        embedded=progress.embedded,
        replaced=progress.replaced,
        unchanged=progress.unchanged,
        tokens_used=progress.tokens_used,
    )


def _hold_mismatch(job: JobContext, store: JobStore) -> JobResult:
    """Records the hold, or says plainly that it was not recorded. Whatever
    happens the run ends: every later job would meet the same mismatch. A hold
    that cannot be saved is never turned into a job failure, and no substitute
    is kept in memory: the job stays `processing` until stale recovery, when
    the hold is attempted again."""
    try:
        store.hold(
            job,
            reason=HOLD_PROVIDER_SPEC_MISMATCH,
            provider_wide=True,
            error_classification="deterministic",
            error_message="provider identity does not match the job's model spec",
            refund_attempt=True,
        )
    except SessionOwnershipError:
        raise
    except EmbeddingJobSupersededError:
        return JobResult(JobOutcome.SUPERSEDED, note="provider_spec_mismatch", abort_run=True)
    except Exception as exc:  # noqa: BLE001 - only the category or type name is kept
        return JobResult(
            JobOutcome.UNRECORDED,
            note="provider_spec_mismatch_not_recorded",
            abort_run=True,
            provider_error="provider/specification mismatch hold",
            recording_error=(
                exc.kind if isinstance(exc, EmbeddingStoreError) else type(exc).__name__
            ),
        )
    return JobResult(
        JobOutcome.HELD,
        note="provider_spec_mismatch",
        abort_run=True,
        hold_reason=HOLD_PROVIDER_SPEC_MISMATCH,
    )


def run_job(
    job: JobContext,
    *,
    store: JobStore,
    provider: EmbeddingProvider,
    spec: EmbeddingModelSpec,
    budget: EmbeddingRunBudget,
    config: ProcessorConfig,
) -> JobResult:
    """`process_job` with a backstop: an exception that escapes it (for
    example a persistence-layer error while checking eligibility) is
    classified and recorded on the job instead of being lost, so a claimed
    job never stays `processing` because of an exception alone. If the
    store is itself unusable the recording step raises and the caller's
    stale-job reclaim recovers the job later."""
    try:
        return process_job(
            job, store=store, provider=provider, spec=spec, budget=budget, config=config
        )
    except SessionOwnershipError:
        raise
    except Exception as exc:  # noqa: BLE001 - classified; message never persisted
        try:
            return _failure(job, store, config, exc, 0, 0, 0, 0)
        except EmbeddingJobSupersededError:
            return _superseded(_Progress())
        except EmbeddingStoreError as failure:
            return _database_failure(_Progress(), failure)


def _request_exposure(exc: BaseException) -> tuple[bool, bool, int | None]:
    """(request attempted, possibly billed, vendor-reported tokens) for a
    provider failure. Adapters that issued a request say so on the error. A
    Nexus embedding error without that evidence, other than a transient one,
    was raised before sending. Anything else (a transient error from a double
    or future adapter, or an unrecognized exception) may have happened after
    the request left, so it is counted."""
    if isinstance(exc, EmbeddingError):
        if exc.request_attempted:
            return True, exc.possibly_billed, exc.reported_input_tokens
        if classify(exc) != "transient":
            return False, False, None
    return True, True, None


def _plan_batches(
    pending: Sequence[_PendingItem], *, batch_size: int, provider: EmbeddingProvider
) -> list[list[_PendingItem]]:
    """Splits `pending` into batches of at most `batch_size` inputs and, when
    the provider declares an aggregate size cap (`max_batch_input_size`, in
    the units of its `input_size`), at most that total, so a batch is split
    here instead of being rejected whole by the provider. An input larger
    than the cap on its own still forms a batch of one and is rejected by the
    provider's own check as a terminal input error."""
    size_of = getattr(provider, "input_size", None)
    cap = getattr(provider, "max_batch_input_size", None)
    limit = cap if callable(size_of) and isinstance(cap, int) and cap > 0 else None
    batches: list[list[_PendingItem]] = []
    current: list[_PendingItem] = []
    current_size = 0
    for item in pending:
        size = size_of(item[1]) if limit is not None and callable(size_of) else 0
        over_size = limit is not None and current_size + size > limit
        if current and (len(current) >= batch_size or over_size):
            batches.append(current)
            current, current_size = [], 0
        current.append(item)
        current_size += size
    if current:
        batches.append(current)
    return batches


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _failure(
    job: JobContext,
    store: JobStore,
    config: ProcessorConfig,
    exc: BaseException,
    embedded: int,
    replaced: int,
    unchanged: int,
    tokens_used: int,
) -> JobResult:
    """Disposition of a failed attempt. Credentials, quota and configuration
    problems are provider-wide and not this job's fault: the job is **held**
    for an operator (attempt refunded; the failed request is in the call log),
    never left claimable. Rate limits delay the provider queue by the later of
    the vendor's delay and backoff, never earlier, or hold when the vendor
    delay is beyond the automatic limit. Other transient errors delay this job
    only, with backoff, up to the attempt cap. Everything else fails. A rate
    limit on the final attempt fails the job and still ends the run."""
    classification = classify(exc)
    summary = safe_summary(exc)

    def result(outcome: JobOutcome, **extra: Any) -> JobResult:
        return JobResult(
            outcome,
            embedded=embedded,
            replaced=replaced,
            unchanged=unchanged,
            tokens_used=tokens_used,
            **extra,
        )

    if isinstance(exc, EmbeddingOwnershipLostError):
        # No request was made. Not the job's fault: refund, end the run.
        store.requeue(
            job,
            error_classification=None,
            error_message=None,
            note="worker_ownership_lost",
            refund_attempt=True,
        )
        return result(JobOutcome.REQUEUED, note="worker_ownership_lost", abort_run=True)

    if isinstance(exc, EmbeddingAuthError):
        return _hold(
            job, store, summary, classification, HOLD_PROVIDER_CREDENTIALS_OR_QUOTA, True, result
        )
    if isinstance(exc, EmbeddingConfigurationError):
        return _hold(job, store, summary, classification, HOLD_PROVIDER_CONFIGURATION, True, result)

    if classification == "transient" and job.attempt_count < config.max_attempts:
        now = config.clock()
        if isinstance(exc, EmbeddingRateLimitError):
            plan = plan_rate_limit_retry(
                job.attempt_count,
                vendor_delay_seconds=exc.retry_after_seconds,
                now=now,
                jitter=config.jitter,
            )
            if plan.hold:
                assert plan.hold_reason is not None
                return _hold(
                    job,
                    store,
                    summary,
                    classification,
                    plan.hold_reason,
                    False,  # a request was made and rate limited: the attempt stays consumed
                    result,
                    retry_after_seconds=exc.retry_after_seconds,
                )
            store.requeue(
                job,
                error_classification=classification,
                error_message=summary,
                note="transient_failure_requeued",
                refund_attempt=False,
                retry_not_before=plan.not_before,
                provider_wide=True,
            )
            return result(
                JobOutcome.REQUEUED,
                note="transient_failure_requeued",
                abort_run=True,
                retry_after_seconds=exc.retry_after_seconds,
                retry_not_before=plan.not_before,
            )
        plan = plan_transient_retry(job.attempt_count, now=now, jitter=config.jitter)
        store.requeue(
            job,
            error_classification=classification,
            error_message=summary,
            note="transient_failure_requeued",
            refund_attempt=False,
            retry_not_before=plan.not_before,
            provider_wide=False,
        )
        return result(
            JobOutcome.REQUEUED,
            note="transient_failure_requeued",
            retry_not_before=plan.not_before,
        )

    store.mark_failed(job, error_classification=classification, error_message=summary)
    if isinstance(exc, EmbeddingRateLimitError):
        # The job is finished, but the vendor's limit is not: end this run so
        # no further job is sent. Nothing durable carries this to a later run
        # (a failed job cannot be `provider_wide`).
        return result(
            JobOutcome.FAILED,
            note=summary,
            abort_run=True,
            retry_after_seconds=exc.retry_after_seconds,
        )
    return result(JobOutcome.FAILED, note=summary)


def _hold(
    job: JobContext,
    store: JobStore,
    summary: str,
    classification: str,
    reason: str,
    refund_attempt: bool,
    result: Callable[..., JobResult],
    *,
    retry_after_seconds: float | None = None,
) -> JobResult:
    store.hold(
        job,
        reason=reason,
        provider_wide=True,
        error_classification=classification,
        error_message=summary,
        refund_attempt=refund_attempt,
    )
    return result(
        JobOutcome.HELD,
        note=f"held:{reason}",
        abort_run=True,
        hold_reason=reason,
        retry_after_seconds=retry_after_seconds,
    )
