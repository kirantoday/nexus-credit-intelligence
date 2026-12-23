"""The statements the extraction queue sends must skip locked rows.

Offline: the repository functions are given a session that only records what it
is asked to execute. PostgreSQL's locking itself is not exercised here.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.repositories import document_extraction_repository as repository


class _Recorder:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement: Any) -> _Recorder:
        compiled = statement.compile(dialect=postgresql.dialect())
        self.statements.append(" ".join(str(compiled).split()))
        return self

    def scalars(self) -> _Recorder:
        return self

    def first(self) -> None:
        return None

    def all(self) -> list[Any]:
        return []

    def flush(self) -> None:
        return None


@pytest.mark.parametrize(
    "call",
    [
        repository.claim_next_pending,
        lambda db: repository.reclaim_stale_processing(
            db, stale_after=datetime.now(UTC), max_attempts=3
        ),
    ],
    ids=["claim", "reclaim"],
)
def test_the_queue_locks_rows_and_skips_locked_ones(call: Callable[[Any], object]) -> None:
    session = _Recorder()
    call(session)
    (statement,) = session.statements
    assert statement.endswith("FOR UPDATE SKIP LOCKED")
