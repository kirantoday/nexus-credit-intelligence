"""Static checks of the inactive workflow template. It is parsed, never run."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from tests.ci_database import profile
from tests.unit.ci_database_support import ci_environment

_ROOT = Path(__file__).resolve().parents[3]
_TEMPLATE = _ROOT / "docs" / "proposed" / "10D-ci-database-workflow.yml.template"
_WORKFLOWS = _ROOT / ".github" / "workflows"


def _template() -> tuple[str, dict[Any, Any]]:
    source = _TEMPLATE.read_text(encoding="utf-8")
    return source, yaml.safe_load(source)


def test_no_database_workflow_is_active() -> None:
    assert [p.name for p in _WORKFLOWS.iterdir()] == ["ci.yml"]
    active = (_WORKFLOWS / "ci.yml").read_text(encoding="utf-8").lower()
    for word in ("postgres", "ci_database", "nexus_ci", "docker"):
        assert word not in active


def test_the_trigger_permissions_and_runner_are_restricted() -> None:
    _, workflow = _template()
    # YAML 1.1 reads the key `on` as true.
    assert workflow[True] == {"push": {"branches": ["ci-database/**"]}}
    assert workflow["permissions"] == {"contents": "read"}
    (job,) = workflow["jobs"].values()
    assert job["runs-on"] == "ubuntu-24.04"
    assert 0 < job["timeout-minutes"] <= 30
    assert profile.REPOSITORY in job["if"]
    assert not {"environment", "services", "container"} & set(job)
    assert profile.WORKFLOW_PATH == ".github/workflows/database-integration.yml"


def test_no_secret_password_or_masked_failure_is_in_the_template() -> None:
    source, _ = _template()
    code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    assert "secrets." not in code
    for forbidden in ("continue-on-error", "self-hosted", "pull_request", "DATABASE_URL"):
        assert forbidden not in code
    assert not re.search(r"PASSWORD[:=]\s*[\"']?[A-Za-z0-9]{8}", code)
    assert code.count("::add-mask::") == 1
    assert code.index("::add-mask::") < code.index('> "$RUNNER_TEMP/nexus-ci/$role"')


def test_the_image_and_actions_are_pinned_and_the_port_is_loopback_only() -> None:
    source, workflow = _template()
    (job,) = workflow["jobs"].values()
    assert re.fullmatch(
        r"pgvector/pgvector:0\.8\.0-pg17@sha256:[0-9a-f]{64}", job["env"]["NEXUS_PG_IMAGE"]
    )
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"actions/[\w-]+@[0-9a-f]{40}", step["uses"])
    assert "persist-credentials: false" in source
    assert re.findall(r"--publish (\S+)", source) == ["127.0.0.1:55432:5432"]
    # Otherwise the image creates an extra database and provisioning refuses the server.
    assert "--env POSTGRES_DB=postgres " in source
    assert "--tmpfs /var/lib/postgresql/data" in source and "--volume " not in source


def test_the_stages_run_in_order_and_disposal_always_runs() -> None:
    source, workflow = _template()
    (job,) = workflow["jobs"].values()
    calls = re.findall(r"tests\.ci_database\.run ([a-z]+(?: (?:released|\d{4}))?)", source)
    assert calls == [
        "provision",
        "migrate released",
        "migrate 0021",
        "migrate 0022",
        "migrate 0023",
        "verify",
    ]
    assert job["steps"][-1]["if"] == "always()"
    assert "pytest" not in "".join(step.get("run", "") for step in job["steps"])


def test_the_template_supplies_exactly_what_the_profile_requires() -> None:
    source, workflow = _template()
    (job,) = workflow["jobs"].values()
    supplied = set(job["env"]) | set(re.findall(r"(NEXUS_CI_[A-Z_]+)=", source))
    needed = {n for n in ci_environment("provision") if n.startswith("NEXUS_")}
    assert needed <= supplied
