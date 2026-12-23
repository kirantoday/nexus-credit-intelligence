"""Synthetic FRED observations for database tests.

These tests must not depend on a FRED sync having happened before. Each creates
its own observations inside `db_session`, which is always rolled back. The values
are invented; their provenance says so (provider and classification `synthetic`).

The application reads the newest observation of a series, so the synthetic one is
dated after whatever the database already holds. On an empty database the date is
fixed; nothing depends on today's date. Existing rows are never changed, except
that the series' `last_synced_at` is refreshed (and rolled back) so that the
freshness the test expects does not depend on when a real sync last ran.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.types import DataClassification, ProviderName, TransformationType
from app.domain.fred import FredObservationCreate, FredSeriesRegistryCreate
from app.domain.provenance import ProvenanceCreate
from app.repositories import fred_repository, provenance_repository

EMPTY_DATABASE_DATE = date(2026, 1, 15)
CATEGORY = "synthetic_test_fixture"
_TITLES = {
    "SOFR": "Secured Overnight Financing Rate",
    "BAMLH0A0HYM2": "ICE BofA US High Yield Index Option-Adjusted Spread",
}


@dataclass(frozen=True)
class SyntheticSeries:
    """What a test should read back."""

    series_id: str
    title: str
    units: str
    value: Decimal
    as_of_date: date


def observation_dates(latest: date | None) -> tuple[date, date]:
    """(newest, older): both free, and both after anything already stored."""
    newest = EMPTY_DATABASE_DATE
    if latest is not None:
        newest = max(newest, latest + timedelta(days=2))
    return newest, newest - timedelta(days=1)


def seed_synthetic_series(
    db: Session, series_id: str, *, value: Decimal, older_value: Decimal
) -> SyntheticSeries:
    """Adds two observations; only the newer one is the right answer."""
    now = datetime.now(UTC)
    existing = fred_repository.get_series(db, series_id)
    if existing is None:
        metadata = FredSeriesRegistryCreate(
            series_id=series_id,
            title=_TITLES[series_id],
            category=CATEGORY,
            units="Percent",
            frequency="Daily",
            last_synced_at=now,
        )
    else:
        metadata = FredSeriesRegistryCreate(
            **{**existing.model_dump(), "last_synced_at": now},
        )
    series = fred_repository.upsert_series(db, metadata)

    latest = fred_repository.get_latest_observation(db, series_id)
    newest, older = observation_dates(latest.obs_date if latest is not None else None)
    # The newer row goes in first, so insertion order cannot stand in for date order.
    for obs_date, observed in ((newest, value), (older, older_value)):
        provenance = provenance_repository.create_provenance(
            db,
            ProvenanceCreate(
                provider=ProviderName.SYNTHETIC,
                source_record_id=f"synthetic-test:{series_id}:{obs_date.isoformat()}",
                as_of_date=obs_date,
                retrieved_at=now,
                transformation=TransformationType.REPORTED,
                classification=DataClassification.SYNTHETIC,
            ),
        )
        fred_repository.create_observation(
            db,
            FredObservationCreate(
                series_id=series_id,
                obs_date=obs_date,
                value=observed,
                provenance_id=provenance.id,
            ),
        )
    return SyntheticSeries(series_id, series.title, series.units, value, newest)
