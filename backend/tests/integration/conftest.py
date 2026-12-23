"""Fixtures for integration tests.

No SQLite anywhere (CLAUDE.md). Nothing here reaches a database or a provider by
default: `db_session` (root `conftest.py`) requires the disposable-database
contract in `tests/database_guard.py`, and each live-provider fixture requires
that provider to be named in NEXUS_ALLOW_LIVE_PROVIDER_TESTS, with dedicated
`NEXUS_TEST_*` credentials. See `backend/tests/README.md`.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime

import pytest

from app.ai.factory import get_llm_provider
from app.ai.providers.base import LLMProvider
from app.config import Settings
from app.core.types import DataClassification, ProviderName, TransformationType
from app.domain.provenance import ProvenanceCreate
from app.providers.base.http_client import ThrottledHttpClient
from app.providers.courtlistener.client import build_http_client
from tests import isolation

USER_AGENT_ENV = "NEXUS_TEST_HTTP_USER_AGENT"


@contextmanager
def live_provider(provider: str, *required: str) -> Iterator[dict[str, str]]:
    """Skip when the provider was not requested; fail when it was requested
    with unsafe or incomplete settings."""
    access = isolation.provider_access(provider, os.environ, *required)
    refusal = None
    try:
        values = access.__enter__()
    except isolation.ProviderSkip as exc:
        pytest.skip(str(exc))
    except isolation.ProviderRefusal as exc:
        refusal = str(exc)
    if refusal is not None:
        pytest.fail(f"live provider tests refused: {refusal}", pytrace=False)
    try:
        yield values
    finally:
        access.__exit__(None, None, None)


@pytest.fixture
def sec_http_client() -> Iterator[ThrottledHttpClient]:
    """Live SEC EDGAR client. Needs `sec` in NEXUS_ALLOW_LIVE_PROVIDER_TESTS."""
    with live_provider("sec", USER_AGENT_ENV) as values:
        client = ThrottledHttpClient(user_agent=values[USER_AGENT_ENV])
        try:
            yield client
        finally:
            client.close()


@pytest.fixture
def openfigi_http_client() -> Iterator[ThrottledHttpClient]:
    """Live OpenFIGI client. Needs `openfigi` authorized.

    OpenFIGI's unauthenticated tier has a materially tighter rate limit than
    SEC EDGAR's — a real live 429 was hit running this module's four tests
    back-to-back at the base 0.15s throttle. A longer interval avoids it; the
    optional NEXUS_TEST_OPENFIGI_API_KEY raises the limit substantially.
    """
    with live_provider("openfigi", USER_AGENT_ENV) as values:
        key = os.environ.get("NEXUS_TEST_OPENFIGI_API_KEY", "").strip()
        client = ThrottledHttpClient(
            user_agent=values[USER_AGENT_ENV],
            min_interval_seconds=6.0,
            extra_headers={"X-OPENFIGI-APIKEY": key} if key else None,
        )
        try:
            yield client
        finally:
            client.close()


@pytest.fixture
def fred_http_client() -> Iterator[ThrottledHttpClient]:
    """Live FRED client. Needs `fred` authorized."""
    with live_provider("fred", USER_AGENT_ENV, "NEXUS_TEST_FRED_API_KEY") as values:
        client = ThrottledHttpClient(user_agent=values[USER_AGENT_ENV])
        try:
            yield client
        finally:
            client.close()


@pytest.fixture
def courtlistener_http_client() -> Iterator[ThrottledHttpClient]:
    """Live, authenticated CourtListener client. Needs `courtlistener` authorized."""
    with live_provider("courtlistener", "NEXUS_TEST_COURTLISTENER_API_TOKEN") as values:
        client = build_http_client(
            user_agent="nexus-credit-intelligence-research (tests)",
            api_token=values["NEXUS_TEST_COURTLISTENER_API_TOKEN"],
        )
        try:
            yield client
        finally:
            client.close()


@pytest.fixture
def fred_api_key() -> Iterator[str]:
    with live_provider("fred", "NEXUS_TEST_FRED_API_KEY") as values:
        yield values["NEXUS_TEST_FRED_API_KEY"]


@pytest.fixture
def live_llm_provider() -> Iterator[LLMProvider]:
    """A real, billable `LLMProvider`. Needs `anthropic` authorized."""
    with live_provider("anthropic", "NEXUS_TEST_ANTHROPIC_API_KEY") as values:
        settings = Settings(
            llm_provider="anthropic",
            anthropic_api_key=values["NEXUS_TEST_ANTHROPIC_API_KEY"],
        )
        yield get_llm_provider(settings)


def reported_public_provenance(**overrides: object) -> ProvenanceCreate:
    """A minimal valid `ProvenanceCreate` for tests that just need *some* row.

    Shared across integration test modules rather than duplicated per file.
    """
    defaults: dict[str, object] = dict(
        provider=ProviderName.SEC_EDGAR,
        source_record_id="0000320193-24-000123",
        source_url="https://www.sec.gov/Archives/edgar/data/320193/000032019324000123",
        as_of_date=date.today(),
        retrieved_at=datetime.now(UTC),
        transformation=TransformationType.REPORTED,
        classification=DataClassification.PUBLIC,
    )
    defaults.update(overrides)
    return ProvenanceCreate(**defaults)  # type: ignore[arg-type]
