"""Route-level (FastAPI request/response shape) tests for the Research
Notes API's cross-issuer listing (Research Notes workspace
discoverability follow-up to Milestone 10A).

`GET /api/research-notes` is read-only, so — like `tests/
test_search_routes.py` — these tests can safely hit the route with real
queries against the live `nexus` schema, no mutation risk.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.integration.test_search_service import _fixture
from tests.route_isolation import OfflineSession, error_locations

# Tests marked `requires_database` assert what a real query returns and stay gated;
# the rest run offline against a strict session substitute (backend/tests/README.md).


@pytest.mark.requires_database
def test_list_notes_without_issuer_id_returns_200_with_issuer_fields(
    client: TestClient, db_session: Session
) -> None:
    note = _fixture(db_session)["note"]
    response = client.get("/api/research-notes")
    assert response.status_code == 200
    body = response.json()
    assert "notes" in body
    assert str(note.id) in {row["id"] for row in body["notes"]}
    for note in body["notes"]:
        assert "issuer_legal_name" in note
        assert "issuer_ticker" in note
        assert "issuer_id" in note


@pytest.mark.requires_database
def test_list_notes_with_issuer_id_scopes_results(client: TestClient, db_session: Session) -> None:
    fixture = _fixture(db_session)
    note, issuer_id = fixture["note"], str(fixture["issuer"].id)

    response = client.get("/api/research-notes", params={"issuer_id": issuer_id})
    assert response.status_code == 200
    body = response.json()
    assert str(note.id) in {row["id"] for row in body["notes"]}
    assert all(row["issuer_id"] == issuer_id for row in body["notes"])


@pytest.mark.requires_database
def test_list_notes_with_unknown_issuer_id_returns_empty_list(
    client: TestClient, db_session: Session
) -> None:
    _fixture(db_session)  # a note exists, so an empty answer is a real exclusion
    response = client.get("/api/research-notes", params={"issuer_id": str(uuid4())})
    assert response.status_code == 200
    assert response.json()["notes"] == []


def test_list_notes_invalid_issuer_id_is_rejected(
    client: TestClient, offline_db: OfflineSession
) -> None:
    response = client.get("/api/research-notes", params={"issuer_id": "not-a-uuid"})
    assert response.status_code == 422
    assert error_locations(response) == {("query", "issuer_id")}
