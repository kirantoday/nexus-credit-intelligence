"""Request and token accounting survives local failures (Milestone 10D.2,
Phase 2A.2B, F6). Fake providers only. The budget is per run and in memory: it
does not survive a restart and is not shared between workers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.embeddings.budget import EmbeddingRunBudget
from app.embeddings.dimensions import EmbeddingModelSpec
from app.embeddings.errors import (
    EmbeddingInputError,
    EmbeddingRateLimitError,
    EmbeddingTransientError,
)
from app.embeddings.fake import FakeEmbeddingProvider
from app.embeddings.fingerprint import build_embedding_input, estimate_tokens
from app.embeddings.openai_provider import OpenAIEmbeddingProvider
from app.embeddings.pricing import estimate_cost_usd
from app.embeddings.processor import JobResult, ProcessorConfig, process_job
from app.scripts.run_document_embedding_worker import build_parser, run

from .embedding_support import SPEC, InMemoryJobStore, make_chunks, make_job
from .test_embedding_schema_preflight import _settings

PRICED = EmbeddingModelSpec("openai", "text-embedding-3-large", "v1", SPEC.dimension)


def _priced_fake(**kwargs: Any) -> FakeEmbeddingProvider:
    """A fake that claims the priced model's identity; it sends nothing."""
    return FakeEmbeddingProvider(
        provider_name=PRICED.provider,
        model_id=PRICED.model_id,
        model_version=PRICED.model_version,
        **kwargs,
    )


def _batch_estimate(chunks: int) -> int:
    job = make_job()
    return sum(
        estimate_tokens(
            build_embedding_input(
                document_title=job.document_title,
                section_path=c.section_path,
                content=c.content,
            )
        )
        for c in make_chunks(chunks)
    )


def _process(
    provider: FakeEmbeddingProvider,
    budget: EmbeddingRunBudget,
    *,
    spec: EmbeddingModelSpec = SPEC,
    chunks: int = 2,
    store: InMemoryJobStore | None = None,
) -> JobResult:
    return process_job(
        make_job(),
        store=store or InMemoryJobStore(chunks=make_chunks(chunks)),
        provider=provider,
        spec=spec,
        budget=budget,
        config=ProcessorConfig(batch_size=2, max_attempts=3),
    )


class _LedgerDown(InMemoryJobStore):
    def record_call(self, *_: Any, **__: Any) -> None:
        raise ConnectionError("ledger down")


def test_a_successful_request_is_counted_even_if_the_call_log_write_fails() -> None:
    budget = EmbeddingRunBudget(max_tokens=1_000_000)
    with pytest.raises(ConnectionError):
        _process(FakeEmbeddingProvider(), budget, store=_LedgerDown(chunks=make_chunks(2)))
    assert budget.requests_made == 1 and budget.tokens_used > 0


def test_unknown_usage_still_counts_against_a_cost_ceiling() -> None:
    estimate = _batch_estimate(2)
    one_batch = estimate_cost_usd(
        provider=PRICED.provider, model_id=PRICED.model_id, input_tokens=estimate
    )
    assert one_batch is not None
    budget = EmbeddingRunBudget(max_tokens=1_000_000, max_cost_usd=one_batch * 1.5)
    provider = _priced_fake(report_usage=False)
    store = InMemoryJobStore(chunks=make_chunks(4))

    result = _process(provider, budget, spec=PRICED, chunks=4, store=store)

    assert provider.call_count == 1  # the second batch would pass the ceiling
    assert budget.cost_used_usd == pytest.approx(one_batch)
    assert result.note == "budget_stop:cost_budget_exhausted"
    assert store.calls[0].input_tokens is None  # no estimate is stored as usage
    assert store.calls[0].estimated_cost_usd is None


@pytest.mark.parametrize(
    "error", [RuntimeError("socket closed"), ValueError("bad payload"), KeyError("data")]
)
def test_an_unrecognized_provider_exception_is_assumed_to_have_been_sent(
    error: Exception,
) -> None:
    budget = EmbeddingRunBudget(max_tokens=1_000_000, max_requests=1)
    provider = FakeEmbeddingProvider()
    provider.fail_next(error)
    _process(provider, budget)
    assert budget.requests_made == 1 and budget.tokens_used == _batch_estimate(2)

    second = _process(provider, budget)
    assert provider.call_count == 1 and second.note == "budget_stop:request_limit_reached"


def test_a_local_rejection_before_sending_costs_nothing() -> None:
    budget = EmbeddingRunBudget(max_tokens=1_000_000)
    provider = FakeEmbeddingProvider()
    provider.fail_next(EmbeddingInputError("too long"))  # raised without a request
    _process(provider, budget)
    assert budget.requests_made == 0 and budget.tokens_used == 0


@pytest.mark.parametrize(
    "error",
    [EmbeddingTransientError("timeout"), EmbeddingRateLimitError("429", retry_after_seconds=1)],
)
def test_an_ambiguous_failure_is_counted_once_and_marked_unconfirmed(
    error: Exception,
) -> None:
    budget = EmbeddingRunBudget(max_tokens=1_000_000)
    provider = FakeEmbeddingProvider()
    provider.fail_next(error)
    _process(provider, budget)
    assert budget.requests_made == 1 and budget.tokens_used == _batch_estimate(2)
    assert budget.unconfirmed_tokens == _batch_estimate(2)


def test_vendor_reported_usage_is_counted_as_confirmed() -> None:
    budget = EmbeddingRunBudget(max_tokens=1_000_000)
    result = _process(FakeEmbeddingProvider(), budget)
    assert budget.tokens_used == result.tokens_used > 0 and budget.unconfirmed_tokens == 0


def test_the_exact_token_and_request_boundaries_are_allowed_and_no_further() -> None:
    estimate = _batch_estimate(2)
    for budget, note in (
        (EmbeddingRunBudget(max_tokens=estimate), "budget_stop:token_budget_exhausted"),
        (
            EmbeddingRunBudget(max_tokens=1_000_000, max_requests=1),
            "budget_stop:request_limit_reached",
        ),
    ):
        provider = FakeEmbeddingProvider(report_usage=False)
        result = _process(provider, budget, chunks=4)
        assert provider.call_count == 1 and result.note == note


def test_an_insufficient_budget_dispatches_nothing() -> None:
    provider = FakeEmbeddingProvider()
    budget = EmbeddingRunBudget(max_tokens=_batch_estimate(2) - 1)
    _process(provider, budget)
    assert provider.call_count == 0 and budget.requests_made == 0


# --- Phase 2A.2B.1: the limits are approximate, and say so -----------------------


def test_the_token_limit_is_not_described_as_a_hard_ceiling() -> None:
    text = " ".join(build_parser().format_help().split())
    assert "Hard token budget" not in text
    assert "estimate" in text and "can exceed" in text


@pytest.mark.parametrize("extra", [[], ["--max-cost-usd", "1"]], ids=["tokens", "cost"])
def test_a_run_says_its_limits_rest_on_estimates(
    capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    class _Db:
        def close(self) -> None: ...

    service = SimpleNamespace(
        policy_observation=lambda *_a, **_k: None,
        verify_worker_schema=lambda _db: None,
        record_worker_started=lambda *_a, **_k: None,
        reclaim_stale_jobs=lambda *_a, **_k: [],
        process_next_job=lambda *_a, **_k: None,
    )
    code = run(
        ["--max-tokens", "100", *extra],
        settings=_settings(),
        session_factory=_Db,
        service=service,
    )
    assert code == 0
    assert "checked against estimates" in capsys.readouterr().out


@pytest.mark.parametrize(
    "text",
    [
        "The borrower shall not permit the ratio to exceed 4.50 to 1.00.",
        "1,234,567  (89.0)  12.5%  $4,500  2031  " * 20,
        "Consolidated EBITDA, Incremental Facility, make-whole premium",
        "\u501f\u5165\u4eba\u306f\u8ca1\u52d9\u5236\u9650\u6761\u9805" * 50,
        "\u0417\u0430\u0435\u043c\u0449\u0438\u043a " * 50,
        "-\n\x0c  \ufb01nan-\ncial \u00ad cov\u00adenant ",
        "x",
    ],
    ids=["legal", "numbers", "terms", "cjk", "cyrillic", "pdf-artifacts", "one-char"],
)
def test_the_estimate_is_far_below_the_byte_size_of_an_input(text: str) -> None:
    """Characterization: what separates the admission estimate from the
    adapter's byte-size figure. Neither is a verified token count."""
    adapter = OpenAIEmbeddingProvider(api_key="synthetic-key", model_version="v1")
    estimate = estimate_tokens(text)
    assert 1 <= estimate <= adapter.input_size(text)
    if len(text) >= 8:
        assert estimate <= len(text) // 4
