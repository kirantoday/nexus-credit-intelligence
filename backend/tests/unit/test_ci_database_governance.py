"""The documents that permit the CI containers must agree with each other."""

from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]


def _read(path: str) -> str:
    return (_ROOT / path).read_text(encoding="utf-8")


def test_both_exceptions_are_accepted_and_named_in_the_governing_documents() -> None:
    log = _read("ARCHITECTURE_DECISIONS.md")
    for number in ("022", "023"):
        record = log.split(f"## ADR-{number}:", 1)[1].split("\n## ", 1)[0]
        assert re.search(r"\*\*Status:\*\* Accepted", record)
        for document in ("PLAN.md", "CLAUDE.md"):
            assert f"ADR-{number}" in _read(document), document
        proposed = list((_ROOT / "docs" / "proposed").glob(f"ADR-{number}-*.md"))
        assert len(proposed) == 1 and "(accepted)" in proposed[0].read_text(encoding="utf-8")


def test_the_test_container_storage_matches_the_accepted_record() -> None:
    record = _read("ARCHITECTURE_DECISIONS.md").split("## ADR-023:", 1)[1]
    assert "`tmpfs` at `/tmp`" in record and "bind mounts and volumes stay prohibited" in record
    template = _read("docs/proposed/10D-ci-database-tests-workflow.yml.template")
    assert re.findall(r"--tmpfs (\S+)", template) == [
        "/var/lib/postgresql/data:rw",
        "/tmp:rw,noexec,nosuid,nodev,size=256m",
    ]


def test_the_build_context_excludes_secrets_and_repository_metadata() -> None:
    lines = _read("backend/tests/ci_database/Dockerfile.tests.dockerignore").splitlines()
    rules = [line for line in lines if line and not line.startswith("#")]
    assert rules[0] == "*"
    assert {"**/.env", "**/.env.*", "**/.git", "**/*.key", "**/*.pem"} <= set(rules)
    allowed = {r[1:] for r in rules if r.startswith("!")}
    assert allowed == {"pyproject.toml", "alembic.ini", "app", "alembic", "eval", "tests"}
