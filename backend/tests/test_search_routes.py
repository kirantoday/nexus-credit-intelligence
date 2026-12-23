"""Route-level (FastAPI request/response shape) tests for the Universal
Search API (PLAN.md 4.13, 8; Milestone 12A).

`GET /api/search` is read-only, so unlike `tests/test_alerts_routes.py`
(which has to stay read-only by targeting a nonexistent id), these tests
can safely hit the route with real, arbitrary queries against the live
`nexus` schema — no mutation risk either way.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.integration.test_search_service import _ISSUER_NAME, _fixture
from tests.route_isolation import OfflineSession, error_locations

# Tests marked `requires_database` assert what a real query returns and stay gated;
# the rest run offline against a strict session substitute (backend/tests/README.md).


@pytest.mark.requires_database
def test_search_returns_200_with_expected_shape(client: TestClient, db_session: Session) -> None:
    issuer = _fixture(db_session)["issuer"]
    response = client.get("/api/search", params={"q": _ISSUER_NAME, "limit": 5})
    assert response.status_code == 200
    body = response.json()
    assert body["query"] == _ISSUER_NAME
    assert "exact_matches" in body
    issuers = [g for g in body["groups"] if g["entity_type"] == "issuer"]
    assert [hit["entity_id"] for g in issuers for hit in g["results"]] == [str(issuer.id)]


def test_search_empty_query_returns_empty_result_shape(
    client: TestClient, offline_db: OfflineSession
) -> None:
    response = client.get("/api/search", params={"q": ""})
    assert response.status_code == 200
    body = response.json()
    assert body["exact_matches"] == []
    assert body["groups"] == []


def test_search_missing_q_param_defaults_to_empty(
    client: TestClient, offline_db: OfflineSession
) -> None:
    """`q` has a default, so a request with no query param at all must not
    422 — it should behave like an empty search."""
    response = client.get("/api/search")
    assert response.status_code == 200
    assert response.json()["groups"] == []


def test_search_limit_out_of_range_is_rejected(
    client: TestClient, offline_db: OfflineSession
) -> None:
    response = client.get("/api/search", params={"q": "Trinseo", "limit": 100})
    assert response.status_code == 422
    assert error_locations(response) == {("query", "limit")}


@pytest.mark.requires_database
def test_search_group_entity_types_are_within_the_approved_set(
    client: TestClient, db_session: Session
) -> None:
    """Locks in the exclusions from the architecture review: no group in a
    real response may ever be research_evidence, research_note_version,
    audit_event, or docket_document — those have no repository function
    and no `SearchEntityType` member at all, but this test proves it end
    to end through the real route, not just by code inspection.
    `research_document` was added (title/metadata only) in Milestone
    10B-5."""
    allowed = {
        "issuer",
        "security",
        "alert_event",
        "court_docket",
        "court_docket_entry",
        "collection",
        "research_note",
        "research_document",
        "sec_filing",
    }
    _fixture(db_session)
    response = client.get("/api/search", params={"q": "Zylospan", "limit": 5})
    assert response.status_code == 200
    body = response.json()
    assert body["groups"], "the fixture matches several entity types"
    for group in body["groups"]:
        assert group["entity_type"] in allowed
    for hit in body["exact_matches"]:
        assert hit["entity_type"] in allowed
