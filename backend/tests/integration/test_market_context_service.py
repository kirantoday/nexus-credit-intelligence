"""Integration tests for market_context_service against PostgreSQL.

Each test creates its own synthetic observations (`synthetic_fred.py`) and reads
them back through the service. "Real" in the test names means a real database
query: these tests say nothing about live-synced FRED data, which only the gated
live-provider tests exercise.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.freshness import FreshnessTier
from app.core.types import ProviderName
from app.services import market_context_service
from tests.integration.synthetic_fred import SyntheticSeries, seed_synthetic_series


def _seed_both(db: Session) -> tuple[SyntheticSeries, SyntheticSeries]:
    """Different values per series, so a swapped series cannot pass."""
    sofr = seed_synthetic_series(db, "SOFR", value=Decimal("4.1234"), older_value=Decimal("1.1111"))
    high_yield = seed_synthetic_series(
        db, "BAMLH0A0HYM2", value=Decimal("7.6543"), older_value=Decimal("2.2222")
    )
    return sofr, high_yield


def test_get_market_context_returns_real_sofr(db_session: Session) -> None:
    sofr, _ = _seed_both(db_session)

    context = market_context_service.get_market_context(db_session)

    assert context.sofr is not None
    assert context.sofr.series_id == "SOFR"
    assert context.sofr.title == "Secured Overnight Financing Rate"
    assert context.sofr.value == sofr.value
    assert context.sofr.units == sofr.units
    assert context.sofr.as_of_date == sofr.as_of_date
    assert context.sofr.provider is ProviderName.FRED
    assert context.sofr.freshness is FreshnessTier.LIVE


def test_get_market_context_returns_real_high_yield_oas(db_session: Session) -> None:
    _, high_yield = _seed_both(db_session)

    context = market_context_service.get_market_context(db_session)

    assert context.high_yield_oas is not None
    assert context.high_yield_oas.series_id == "BAMLH0A0HYM2"
    assert context.high_yield_oas.value == high_yield.value
    assert context.high_yield_oas.units == high_yield.units
    assert context.high_yield_oas.as_of_date == high_yield.as_of_date
    assert context.high_yield_oas.freshness is FreshnessTier.LIVE
    assert context.high_yield_oas.provider is ProviderName.FRED
