"""The synthetic FRED helper, with in-memory stand-ins for the repositories.

This shows the helper's own decisions. It does not show PostgreSQL behaviour.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.core.freshness import FreshnessTier
from app.core.types import DataClassification, ProviderName
from app.domain.fred import FredSeriesRegistry
from app.services import market_context_service
from tests.integration import synthetic_fred as helper


class _Store:
    def __init__(self) -> None:
        self.series: dict[str, FredSeriesRegistry] = {}
        self.observations: dict[tuple[str, date], Any] = {}
        self.provenance: list[Any] = []

    def get_series(self, db: Any, series_id: str) -> FredSeriesRegistry | None:
        return self.series.get(series_id)

    def upsert_series(self, db: Any, data: Any) -> FredSeriesRegistry:
        self.series[data.series_id] = FredSeriesRegistry(**data.model_dump())
        return self.series[data.series_id]

    def create_observation(self, db: Any, data: Any) -> Any:
        key = (data.series_id, data.obs_date)
        assert key not in self.observations, "the unique index would refuse this"
        self.observations[key] = data
        return data

    def get_latest_observation(self, db: Any, series_id: str) -> Any:
        found = [o for (s, _), o in self.observations.items() if s == series_id]
        return max(found, key=lambda o: o.obs_date, default=None)

    def create_provenance(self, db: Any, data: Any) -> Any:
        self.provenance.append(data)
        return SimpleNamespace(id=uuid4())


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    fake = _Store()
    for name in ("get_series", "upsert_series", "create_observation", "get_latest_observation"):
        monkeypatch.setattr(helper.fred_repository, name, getattr(fake, name))
    monkeypatch.setattr(helper.provenance_repository, "create_provenance", fake.create_provenance)
    return fake


# The helper never touches the session itself, so it can neither commit nor close it.
_SESSION: Any = object()
_VALUES = {"value": Decimal("4.1234"), "older_value": Decimal("1.1111")}


@pytest.mark.parametrize(
    ("latest", "newest"),
    [
        (None, date(2026, 1, 15)),
        (date(2020, 3, 1), date(2026, 1, 15)),
        (date(2026, 1, 14), date(2026, 1, 16)),
        (date(2026, 1, 15), date(2026, 1, 17)),
        (date(2027, 6, 30), date(2027, 7, 2)),
    ],
)
def test_both_dates_are_free_and_after_existing_data(latest: date | None, newest: date) -> None:
    chosen, older = helper.observation_dates(latest)
    assert (chosen, older) == (newest, newest - timedelta(days=1))
    assert latest is None or older > latest


def test_an_empty_database_gets_a_labelled_synthetic_series(store: _Store) -> None:
    seeded = helper.seed_synthetic_series(_SESSION, "SOFR", **_VALUES)
    assert store.series["SOFR"].category == helper.CATEGORY
    assert store.series["SOFR"].units == "Percent"
    assert seeded.as_of_date == helper.EMPTY_DATABASE_DATE
    assert {p.provider for p in store.provenance} == {ProviderName.SYNTHETIC}
    assert {p.classification for p in store.provenance} == {DataClassification.SYNTHETIC}

    context = market_context_service.get_market_context(_SESSION)
    assert context.sofr is not None and context.sofr.value == seeded.value
    assert context.sofr.freshness is FreshnessTier.LIVE
    assert context.high_yield_oas is None


def test_existing_data_is_kept_and_the_synthetic_row_is_still_the_newest(store: _Store) -> None:
    long_ago = datetime(2025, 1, 1, tzinfo=UTC)
    existing = FredSeriesRegistry(
        series_id="SOFR",
        title="Secured Overnight Financing Rate",
        category="rates",
        units="Percent",
        frequency="Daily, 7-Day",
        redistribution_allowed=False,
        last_synced_at=long_ago,
    )
    store.series["SOFR"] = existing
    held = SimpleNamespace(series_id="SOFR", obs_date=date(2027, 6, 30), value=Decimal("9"))
    store.observations[("SOFR", held.obs_date)] = held

    seeded = helper.seed_synthetic_series(_SESSION, "SOFR", **_VALUES)

    kept = store.series["SOFR"].model_dump(exclude={"last_synced_at"})
    assert kept == existing.model_dump(exclude={"last_synced_at"})
    assert store.series["SOFR"].last_synced_at > long_ago
    assert store.observations[("SOFR", held.obs_date)] is held
    latest = store.get_latest_observation(_SESSION, "SOFR")
    assert (latest.value, latest.obs_date) == (seeded.value, date(2027, 7, 2))


def test_seeding_twice_does_not_collide(store: _Store) -> None:
    first = helper.seed_synthetic_series(_SESSION, "SOFR", **_VALUES)
    second = helper.seed_synthetic_series(_SESSION, "SOFR", **_VALUES)
    assert second.as_of_date > first.as_of_date
    assert len(store.observations) == 4
