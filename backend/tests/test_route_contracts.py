"""Offline response contracts for routes whose real tests need a database
(Milestone 10D.2, Phase 2A.3).

The real route, service, repository and schema code run on synthetic rows.
These check parameter forwarding, orchestration and serialization. They do
**not** show that any query returns the right rows from PostgreSQL: that is
what the gated tests in the `test_*_routes.py` files are for.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.core.types import (
    AccessClassification,
    Conviction,
    DocumentExtractionSourceType,
    DocumentExtractionStatus,
    ResearchDocumentType,
    SearchEntityType,
    ThesisStatus,
)
from app.models.document_extraction import DocumentExtraction
from app.models.research import ResearchNote
from app.models.research_document import ResearchDocument
from app.repositories import search_repository
from app.repositories.search_repository import SearchHit
from app.services import search_service
from tests.route_isolation import OfflineSession

_ISSUER = UUID(int=11)
_DOCUMENT = UUID(int=22)
_WHEN = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def _row(model: type, **values: Any) -> Any:
    blank = {column.name: None for column in model.__table__.columns}  # type: ignore[attr-defined]
    return model(**{**blank, **values})


def _extraction(number: int, **values: Any) -> Any:
    return _row(
        DocumentExtraction,
        id=UUID(int=number),
        source_type=list(DocumentExtractionSourceType)[0].value,
        research_document_id=_DOCUMENT,
        status=list(DocumentExtractionStatus)[0].value,
        attempt_count=0,
        created_at=_WHEN,
        is_current=False,
        **values,
    )


def test_extractions_are_listed_for_the_requested_document_in_query_order(
    client: TestClient, offline_db: OfflineSession
) -> None:
    offline_db.expect_query(
        DocumentExtraction, [_extraction(2, page_count=7), _extraction(1, error_message="m")]
    )

    body = client.get(f"/api/research-documents/{_DOCUMENT}/extractions").json()

    assert [e["id"] for e in body["extractions"]] == [str(UUID(int=2)), str(UUID(int=1))]
    first, second = body["extractions"]
    assert first["page_count"] == 7 and first["chunk_count"] is None
    assert second["error_message"] == "m"
    assert "structured_artifact_storage_key" not in first  # internal, never returned
    assert offline_db.bound_values() == [_DOCUMENT]
    assert "ORDER BY" in offline_db.sql() and "created_at DESC" in offline_db.sql()


def _document_row() -> tuple[Any, str, str | None]:
    document = _row(
        ResearchDocument,
        id=_DOCUMENT,
        issuer_id=_ISSUER,
        document_type=ResearchDocumentType.CREDIT_AGREEMENT.value,
        title="Synthetic agreement",
        original_filename="synthetic.pdf",
        raw_payload_id=UUID(int=33),
        extracted_text="internal text",
        document_date=date(2026, 1, 2),
        confidentiality_classification=AccessClassification.STANDARD.value,
        provenance_id=UUID(int=44),
        is_archived=False,
        created_at=_WHEN,
        updated_at=_WHEN,
    )
    return document, "Synthetic Holdings", None


def test_listed_documents_carry_issuer_fields_and_no_internal_ones(
    client: TestClient, offline_db: OfflineSession
) -> None:
    offline_db.expect_query(ResearchDocument, [_document_row()])

    (document,) = client.get("/api/research-documents").json()["documents"]

    assert document["issuer_legal_name"] == "Synthetic Holdings"
    assert document["issuer_ticker"] is None
    assert document["document_type"] == "credit_agreement"
    assert document["document_date"] == "2026-01-02"
    assert not {"extracted_text", "raw_payload_id", "provenance_id"} & set(document)
    assert "is_archived IS false" in offline_db.sql()  # archived are hidden by default


@pytest.mark.parametrize(
    ("params", "bound", "hides_archived"),
    [
        ({"issuer_id": str(_ISSUER)}, [_ISSUER], True),
        ({"document_type": "credit_agreement"}, ["credit_agreement"], True),
        ({"include_archived": "true"}, [], False),
    ],
    ids=["issuer", "type", "archived"],
)
def test_document_filters_reach_the_query(
    client: TestClient,
    offline_db: OfflineSession,
    params: dict[str, str],
    bound: list[Any],
    hides_archived: bool,
) -> None:
    offline_db.expect_query(ResearchDocument)

    response = client.get("/api/research-documents", params=params)

    assert response.json() == {"documents": []}
    assert offline_db.bound_values() == bound
    assert ("is_archived IS false" in offline_db.sql()) is hides_archived


def _note_row() -> tuple[Any, str, str | None]:
    note = _row(
        ResearchNote,
        id=UUID(int=55),
        issuer_id=_ISSUER,
        title="Synthetic thesis",
        thesis_status=list(ThesisStatus)[0].value,
        conviction=list(Conviction)[0].value,
        access_classification=list(AccessClassification)[0].value,
        is_demo=True,
        current_version_number=3,
        is_archived=False,
        created_at=_WHEN,
        updated_at=_WHEN,
    )
    return note, "Synthetic Holdings", "SYN"


def test_listed_notes_carry_issuer_fields(client: TestClient, offline_db: OfflineSession) -> None:
    offline_db.expect_query(ResearchNote, [_note_row()])

    (note,) = client.get("/api/research-notes").json()["notes"]

    assert (note["issuer_id"], note["issuer_legal_name"], note["issuer_ticker"]) == (
        str(_ISSUER),
        "Synthetic Holdings",
        "SYN",
    )
    assert note["current_version_number"] == 3 and note["evidence_refs"] is None
    assert offline_db.bound_values() == [] and "is_archived IS false" in offline_db.sql()


def test_the_note_issuer_filter_reaches_the_query(
    client: TestClient, offline_db: OfflineSession
) -> None:
    offline_db.expect_query(ResearchNote)

    response = client.get(
        "/api/research-notes", params={"issuer_id": str(_ISSUER), "include_archived": "true"}
    )

    assert response.json() == {"notes": []}
    assert offline_db.bound_values() == [_ISSUER]
    assert "is_archived IS false" not in offline_db.sql()


def _hit(entity_type: SearchEntityType, number: int) -> SearchHit:
    return SearchHit(
        entity_type=entity_type,
        entity_id=UUID(int=number),
        title=f"hit {number}",
        snippet=None,
        issuer_id=_ISSUER,
        collection_type=None,
        context_date=date(2026, 1, 2),
        rank=1.0,
        matched_field="title",
    )


def test_search_trims_forwards_the_limit_removes_exact_repeats_and_keeps_group_order(
    client: TestClient, offline_db: OfflineSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    exact = _hit(SearchEntityType.ISSUER, 1)
    found = {
        SearchEntityType.ISSUER: [exact, _hit(SearchEntityType.ISSUER, 2)],
        SearchEntityType.SEC_FILING: [_hit(SearchEntityType.SEC_FILING, 3)],
    }
    calls: list[tuple[str, int]] = []

    def finder(hits: list[SearchHit]) -> Any:
        def find(_db: Any, query: str, *, limit: int) -> list[SearchHit]:
            calls.append((query, limit))
            return hits

        return find

    monkeypatch.setattr(search_repository, "search_exact_matches", finder([exact]))
    groups = [(kind, finder(found.get(kind, []))) for kind, _ in search_service._GROUP_FUNCTIONS]
    monkeypatch.setattr(search_service, "_GROUP_FUNCTIONS", groups)

    body = client.get("/api/search", params={"q": "  synthetic  ", "limit": 4}).json()

    assert calls == [("synthetic", 4)] * (len(groups) + 1)
    assert body["query"] == "synthetic"
    assert [h["entity_id"] for h in body["exact_matches"]] == [str(UUID(int=1))]
    assert [(g["entity_type"], [h["title"] for h in g["results"]]) for g in body["groups"]] == [
        ("issuer", ["hit 2"]),
        ("sec_filing", ["hit 3"]),
    ]
    assert "rank" not in body["exact_matches"][0]


def test_search_only_queries_the_approved_entity_types() -> None:
    """The excluded kinds have no group function at all."""
    queried = [kind.value for kind, _ in search_service._GROUP_FUNCTIONS]
    assert queried[0] == "issuer" and len(queried) == len(set(queried))
    assert set(queried) == {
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
