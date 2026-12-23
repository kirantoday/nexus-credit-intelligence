"""Removes what a test committed, for the few tests that must commit.

It deletes only rows that did not exist when the test started, identified by
primary key, in the application schema, children before parents. It is for the
serial disposable-database run; it is not a reset tool and takes no free-form
table or condition.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import delete, select, tuple_, update

import app.models  # noqa: F401 - populates the metadata
from app.db.base import NEXUS_SCHEMA, Base

Snapshot = dict[str, set[tuple[Any, ...]]]
# The one reference cycle: cleared before rows are deleted.
_CYCLE = ("raw_provider_payload", "provenance_id")


def _tables() -> list[Any]:
    return [t for t in Base.metadata.sorted_tables if t.schema == NEXUS_SCHEMA]


def snapshot(session: Any) -> Snapshot:
    return {
        table.name: {tuple(row) for row in session.execute(select(*table.primary_key.columns))}
        for table in _tables()
    }


def remove_new_rows(session: Any, before: Snapshot) -> int:
    """Deletes and commits. Returns how many rows were new."""
    after = snapshot(session)
    created = {name: rows - before[name] for name, rows in after.items()}
    tables = {table.name: table for table in _tables()}
    name, column = _CYCLE
    if created[name]:
        table = tables[name]
        key = tuple_(*table.primary_key.columns)
        session.execute(update(table).where(key.in_(created[name])).values({column: None}))
    for table in reversed(_tables()):
        if created[table.name]:
            key = tuple_(*table.primary_key.columns)
            session.execute(delete(table).where(key.in_(created[table.name])))
    session.commit()
    return sum(len(rows) for rows in created.values())


class CleanupError(AssertionError):
    """The database could not be shown to be as the test found it."""


# Set once restoration fails: later committing tests must not build on it.
_dirty: list[str] = []


@contextmanager
def restored(
    session: Any, *, require_empty: bool, release: Callable[[], None] = lambda: None
) -> Iterator[None]:
    """Wraps a test that commits. Takes the baseline first; afterwards releases
    the test's connections, removes its rows and shows the baseline is back,
    whether or not the test passed. `release` must free every lock."""
    if _dirty:
        raise CleanupError(f"an earlier test left the database dirty: {_dirty[0]}")
    before = snapshot(session)
    session.rollback()
    if require_empty and any(before.values()):
        _dirty.append("the baseline was not empty")
        raise CleanupError(_dirty[0])
    try:
        yield
    finally:
        try:
            release()
            session.rollback()
            remove_new_rows(session, before)
            after = snapshot(session)
            session.rollback()
            changed = sorted(name for name in after if after[name] != before[name])
            if changed:
                raise CleanupError(f"rows were not restored in {', '.join(changed)}")
        except Exception as exc:
            reason = str(exc) if isinstance(exc, CleanupError) else type(exc).__name__
            _dirty.append(reason)
            # The test's own failure, if any, stays in the exception chain.
            raise CleanupError(f"cleanup failed: {reason}") from exc


def remaining_rows(session: Any) -> dict[str, int]:
    """Tables that hold anything. A freshly migrated database holds nothing."""
    return {name: len(rows) for name, rows in snapshot(session).items() if rows}
