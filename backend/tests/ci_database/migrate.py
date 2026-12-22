"""Stage C: released history to 0020, then one draft revision per invocation.

The drafts stay where they are. A configuration built here, and only here, names
both `alembic/versions/` and `alembic/drafts/`; the released `alembic.ini` still
sees `versions/` alone. There is no free-form target, no `head` and no downgrade.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import inspect

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from tests.ci_database import verify
from tests.ci_database.profile import TESTER_ROLE, CiProfile
from tests.ci_database.verify import CiVerificationError, run
from tests.integration import embedding_db_guard

BACKEND = Path(__file__).resolve().parents[2]
ENVIRONMENT = Path(__file__).resolve().parent / "alembic_env"

RELEASED_FILES = frozenset(
    {
        "0001_enable_extensions.py",
        "0002_provenance_entitlement_foundation.py",
        "0003_issuer_financial_fact.py",
        "0004_security_and_issuer_synthetic_flag.py",
        "0005_figi_unique_index_and_fred_tables.py",
        "0006_capital_structure_position.py",
        "0007_research_universes_and_filing_monitor.py",
        "0008_court_dockets.py",
        "0009_research_evidence_docket_types.py",
        "0010_market_discovery_and_enrichment_status.py",
        "0011_alert_event_issuer_is_subject.py",
        "0012_brief_view_and_membership_updated_at.py",
        "0013_drop_morning_brief_view.py",
        "0014_ai_call_log.py",
        "0015_research_notes_and_audit_event.py",
        "0016_universal_search_vectors_and_indexes.py",
        "0017_research_documents.py",
        "0018_research_document_search_vector.py",
        "0019_document_extraction_and_document_chunk.py",
        "0020_document_extraction_chunk_clock_timestamp.py",
    }
)
DRAFT_FILES = frozenset(
    {
        "0021_public_document_approval.py",
        "0022_document_embeddings.py",
        "0023_embedding_job_scheduling.py",
    }
)
# stage -> (revision the database must be at, revision to apply up to)
STAGES: dict[str, tuple[str | None, str]] = {
    "released": (None, "0020"),
    "0021": ("0020", "0021"),
    "0022": ("0021", "0022"),
    "0023": ("0022", "0023"),
}
GRANTS = (
    f"GRANT USAGE ON SCHEMA nexus TO {TESTER_ROLE}",
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA nexus TO {TESTER_ROLE}",
    f"REVOKE INSERT, UPDATE, DELETE ON nexus.alembic_version FROM {TESTER_ROLE}",
    f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA nexus TO {TESTER_ROLE}",
)


def alembic_config(backend: Path = BACKEND) -> Config:
    config = Config()
    config.set_main_option("script_location", str(ENVIRONMENT))
    # Both spellings: the separator option was renamed within Alembic 1.x.
    config.set_main_option("path_separator", "os")
    config.set_main_option("version_path_separator", "os")
    config.set_main_option(
        "version_locations",
        os.pathsep.join(str(backend / "alembic" / name) for name in ("versions", "drafts")),
    )
    return config


def verify_graph(backend: Path = BACKEND) -> None:
    """Exactly the reviewed files, forming one chain 0001 to 0023."""
    for directory, expected in (("versions", RELEASED_FILES), ("drafts", DRAFT_FILES)):
        found = {p.name for p in (backend / "alembic" / directory).glob("*.py")}
        if found != expected:
            raise CiVerificationError(f"alembic/{directory} is not the reviewed set of files")
    scripts = ScriptDirectory.from_config(alembic_config(backend))
    if scripts.get_heads() != ["0023"]:
        raise CiVerificationError("unexpected migration head")
    chain = [(s.revision, s.down_revision) for s in scripts.walk_revisions()]
    wanted = [(f"{n:04d}", f"{n - 1:04d}" if n > 1 else None) for n in range(23, 0, -1)]
    if chain != wanted:
        raise CiVerificationError("the migration chain is not linear from 0001 to 0023")


def run_stage(
    engine: Any,
    profile: CiProfile,
    stage: str,
    *,
    upgrade: Callable[[Config, str], None] = command.upgrade,
    inspector_factory: Callable[[Any], Any] = inspect,
) -> None:
    """Verifies, migrates and re-verifies on one connection."""
    if stage not in STAGES:
        raise CiVerificationError("unknown migration stage")
    if profile.purpose != "migrate":
        raise CiVerificationError("migrations need the migration profile")
    before, after = STAGES[stage]
    verify_graph()

    with engine.connect() as connection:
        with connection.begin():
            run(connection, "SET TRANSACTION READ ONLY")
            verify.verify_target(connection, profile)
            verify.verify_extensions(connection)
            verify.verify_revision(connection, before)

        config = alembic_config()
        config.attributes["connection"] = connection
        upgrade(config, after)

        with connection.begin():
            for statement in GRANTS:
                run(connection, statement)

        with connection.begin():
            run(connection, "SET TRANSACTION READ ONLY")
            verify.verify_revision(connection, after)
            verify.verify_tester_grants(connection, after)
            verify.verify_extensions(connection)
            if after == "0023":
                embedding_db_guard.verify_schema(connection, inspector_factory=inspector_factory)
