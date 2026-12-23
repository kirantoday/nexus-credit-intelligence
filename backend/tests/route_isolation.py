"""Offline substitutes for route tests (Milestone 10D.2, Phase 2A.3).

`OfflineSession` stands in for the database session only, so the real route,
service, repository, validation and serialization code all run. It is not a
fake database: it answers exactly the calls a test declared, in order, and
treats everything else (another lookup, another id, any write) as a failure.
It says nothing about what PostgreSQL would return.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from sqlalchemy.dialects import postgresql


class UnexpectedDatabaseUse(AssertionError):
    """A route used the database in a way the test did not declare."""


@contextmanager
def dependency_override(
    app: Any, dependency: Callable[..., Any], replacement: Callable[..., Any]
) -> Iterator[None]:
    """Overrides one FastAPI dependency, then restores exactly what was there.
    Other entries are never touched."""
    overrides = app.dependency_overrides
    had_previous = dependency in overrides
    previous = overrides.get(dependency)
    overrides[dependency] = replacement
    try:
        yield
    finally:
        if had_previous:
            overrides[dependency] = previous
        else:
            overrides.pop(dependency, None)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def all(self) -> list[Any]:
        return list(self._rows)


class OfflineSession:
    def __init__(self) -> None:
        self._gets: list[tuple[type, UUID]] = []
        self._queries: list[tuple[type, list[Any]]] = []
        self.statements: list[Any] = []
        self.violations: list[str] = []

    # --- what a test declares ---------------------------------------------------

    def expect_missing(self, model: type, key: str) -> None:
        """One `session.get(model, key)` that finds nothing."""
        self._gets.append((model, UUID(key)))

    def expect_query(self, model: type, rows: list[Any] | None = None) -> None:
        """One `session.execute(select(model, ...))` returning `rows`."""
        self._queries.append((model, rows or []))

    # --- the session surface the routes may use ----------------------------------

    def get(self, model: type, key: Any) -> None:
        if not self._gets or self._gets[0] != (model, key):
            self._refuse(f"get({model.__name__}, {key})")
        self._gets.pop(0)
        return None

    def execute(self, statement: Any, params: Any = None) -> _Result:
        selected = [d.get("entity") for d in getattr(statement, "column_descriptions", [])]
        if not self._queries or self._queries[0][0] not in selected:
            self._refuse("execute(...)")
        self.statements.append(statement)
        return _Result(self._queries.pop(0)[1])

    def __getattr__(self, name: str) -> Any:
        self._refuse(name)

    # --- checks -------------------------------------------------------------------

    def bound_values(self, index: int = 0) -> list[Any]:
        """The parameters of an executed statement."""
        compiled = self.statements[index].compile(dialect=postgresql.dialect())
        return list(compiled.params.values())

    def sql(self, index: int = 0) -> str:
        return str(self.statements[index].compile(dialect=postgresql.dialect()))

    def verify(self) -> None:
        """Nothing undeclared happened and everything declared did."""
        assert not self.violations, f"undeclared database use: {self.violations}"
        assert not self._gets and not self._queries, "a declared lookup never happened"

    def _refuse(self, what: str) -> None:
        self.violations.append(what)
        raise UnexpectedDatabaseUse(f"undeclared database use: {what}")


class UnusableStorage:
    """A storage client no test expects to be used."""

    def __getattr__(self, name: str) -> Any:
        raise UnexpectedDatabaseUse(f"undeclared storage use: {name}")


def error_locations(response: Any) -> set[tuple[str, ...]]:
    """Where request validation rejected a 422, independent of wording."""
    return {tuple(str(part) for part in error["loc"]) for error in response.json()["detail"]}
