"""The offline route substitutes fail loudly and leave nothing behind
(Milestone 10D.2, Phase 2A.3)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.api.routes.research_documents import _get_storage_client
from app.db.session import get_db
from app.main import app
from app.models.alert import AlertEvent
from app.models.document_extraction import DocumentExtraction
from app.models.research_document import ResearchDocument
from tests.route_isolation import (
    OfflineSession,
    UnexpectedDatabaseUse,
    UnusableStorage,
    dependency_override,
)

_ID = str(UUID(int=7))


def _app() -> Any:
    return SimpleNamespace(dependency_overrides={})


def _dependency() -> None: ...


def _other() -> None: ...


def _first() -> None: ...


def _second() -> None: ...


@pytest.mark.parametrize("fails", [False, True], ids=["normal", "raising"])
def test_an_override_is_removed_and_unrelated_ones_are_untouched(fails: bool) -> None:
    application = _app()
    application.dependency_overrides[_other] = _first
    try:
        with dependency_override(application, _dependency, _second):
            assert application.dependency_overrides[_dependency] is _second
            if fails:
                raise RuntimeError("test body failed")
    except RuntimeError:
        assert fails
    assert application.dependency_overrides == {_other: _first}


def test_a_previous_override_is_restored_not_deleted() -> None:
    application = _app()
    application.dependency_overrides[_dependency] = _first
    with pytest.raises(RuntimeError), dependency_override(application, _dependency, _second):
        raise RuntimeError("boom")
    assert application.dependency_overrides == {_dependency: _first}


def test_each_declaration_is_consumed_once_and_sessions_share_nothing() -> None:
    first, second = OfflineSession(), OfflineSession()
    first.expect_missing(AlertEvent, _ID)
    assert first.get(AlertEvent, UUID(_ID)) is None
    with pytest.raises(UnexpectedDatabaseUse):
        first.get(AlertEvent, UUID(_ID))
    second.verify()  # untouched by the first
    assert second.statements == []


@pytest.mark.parametrize(
    "use",
    [
        lambda db: db.get(AlertEvent, UUID(int=8)),
        lambda db: db.get(ResearchDocument, UUID(_ID)),
        lambda db: db.execute("SELECT 1"),
        lambda db: db.add(object()),
        lambda db: db.flush(),
        lambda db: db.commit(),
    ],
    ids=["wrong-id", "wrong-model", "query", "add", "flush", "commit"],
)
def test_undeclared_use_fails_even_if_the_caller_swallows_it(use: Any) -> None:
    db = OfflineSession()
    db.expect_missing(AlertEvent, _ID)
    with pytest.raises(UnexpectedDatabaseUse):
        use(db)
    with pytest.raises(AssertionError, match="undeclared database use"):
        db.verify()


def test_a_declared_lookup_that_never_happens_fails_verification() -> None:
    db = OfflineSession()
    db.expect_query(DocumentExtraction)
    with pytest.raises(AssertionError, match="never happened"):
        db.verify()


def test_a_route_looking_up_another_identifier_is_detected(client: TestClient) -> None:
    db = OfflineSession()
    db.expect_missing(AlertEvent, str(UUID(int=8)))
    with dependency_override(app, get_db, lambda: db):
        with pytest.raises(UnexpectedDatabaseUse):
            client.post(f"/api/alerts/{_ID}/acknowledge", json={"acted_by": None})


def test_an_unrelated_application_error_is_not_turned_into_a_404(
    client: TestClient, offline_db: OfflineSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("unrelated failure")

    monkeypatch.setattr(offline_db, "get", broken)
    with pytest.raises(RuntimeError, match="unrelated failure"):
        client.get(f"/api/research-documents/{_ID}")


def test_an_invalid_request_given_a_working_lookup_still_does_no_work(
    client: TestClient, offline_db: OfflineSession
) -> None:
    response = client.get("/api/document-extractions/not-a-uuid")
    assert response.status_code == 422 and offline_db.statements == []


def test_the_storage_substitute_refuses_any_use() -> None:
    with pytest.raises(UnexpectedDatabaseUse):
        UnusableStorage().create_signed_url(key="k", expires_in_seconds=1)


def test_the_fixtures_leave_no_override_behind(
    offline_db: OfflineSession, unused_storage: None
) -> None:
    assert _get_storage_client in app.dependency_overrides
    assert app.dependency_overrides[get_db].__name__ == "substitute"


def test_the_previous_tests_overrides_are_gone() -> None:
    """Holds in any order: between tests no override of either kind remains."""
    assert _get_storage_client not in app.dependency_overrides
    current = app.dependency_overrides.get(get_db)
    assert current is None or current.__name__ == "_refuse_application_database"
