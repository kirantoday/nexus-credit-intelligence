"""The inactive database TEST workflow. Parsed; the steps needing neither a
database nor Docker are run with `bash`, with a shell function for Docker."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.ci_database import suite
from tests.unit import test_ci_database_workflow as bootstrap
from tests.unit.ci_database_support import ci_environment

_ROOT = Path(__file__).resolve().parents[3]
_SOURCE = "docs/proposed/10D-ci-database-tests-workflow.yml.template"


def _steps(source: str = _SOURCE) -> tuple[str, dict[Any, Any], list[dict[str, Any]]]:
    text = (_ROOT / source).read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    (job,) = workflow["jobs"].values()
    return text, job, job["steps"]


def _step(identifier: str) -> dict[str, Any]:
    (step,) = (s for s in _steps()[2] if s.get("id") == identifier)
    return step


def test_trigger_permissions_and_run_controls_match_the_bootstrap_workflow() -> None:
    text, job, _ = _steps()
    workflow = yaml.safe_load(text)
    assert workflow[True] == {"push": {"branches": ["ci-database/**"]}}
    assert workflow["permissions"] == {"contents": "read"}
    assert "github.event.created" in job["if"] and "github.run_attempt == '1'" in job["if"]
    assert workflow["concurrency"] == {"group": "database-integration", "cancel-in-progress": False}
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for forbidden in ("secrets.", "continue-on-error", "self-hosted", "pull_request", "set -x"):
        assert forbidden not in code


def test_stages_run_in_order_and_only_disposal_and_summary_follow_a_failure() -> None:
    _, _, steps = _steps()
    order = [s["id"] for s in steps if "id" in s]
    assert order == [
        "reviewed",
        "image",
        "selection",
        "container",
        "provision",
        "released",
        "draft_0021",
        "draft_0022",
        "draft_0023",
        "verify",
        "retire",
        "isolate",
        "tests",
        "dispose",
    ]
    assert [s.get("if") for s in steps if "if" in s] == ["always()", "always()"]
    assert [s.get("if") for s in steps[-2:]] == ["always()", "always()"]
    # The image and the selection check precede every credential.
    names = [s.get("name", "") for s in steps]
    credentials = names.index("Generate throwaway credentials and run identity")
    assert [s.get("id") for s in steps].index("selection") < credentials


def test_shared_bootstrap_steps_are_the_reviewed_ones() -> None:
    _, _, proven = _steps("docs/proposed/10D-ci-database-workflow.yml.template")
    _, _, new = _steps()
    by_name = {s["name"]: s for s in new if "name" in s}
    changed = {
        "Confirm this is the reviewed commit plus the activation only",
        "Start a new PostgreSQL container",
        "Draft 0023",
        "Dispose of the database",
        "Sanitized execution summary",
    }
    for step in proven:
        if "name" in step and step["name"] not in changed:
            assert by_name[step["name"]] == step, step["name"]


def test_the_test_container_gets_no_mount_privilege_or_other_network() -> None:
    script = _step("tests")["run"]
    command = script[script.index("docker run") : script.index("| tee")]
    for required in (
        "--network container:nexus-ci-db",
        "--user 65534:65534",
        "--read-only",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--pids-limit",
    ):
        assert required in command
    assert not re.search(
        r"(^|\s)(-v|--volume|--mount|--privileged|--publish|--env-file)\b", command
    )
    assert "docker.sock" not in script
    # Names only: no value is ever written after a variable.
    assert not re.search(r"--env [A-Z_]+=", command)
    given = set(re.findall(r"--env ([A-Z_0-9]+)", command))
    assert given == set(ci_environment("verify"))


def test_the_database_is_unpublished_and_the_migrator_retired_before_tests() -> None:
    text, _, _ = _steps()
    assert "--publish 127.0.0.1:55432:55432" in text and "-c port=55432" in text
    assert "docker network disconnect bridge nexus-ci-db" in _step("isolate")["run"]
    assert "run retire" in _step("retire")["run"]
    assert 'rm "$RUNNER_TEMP/nexus-ci/tester"' in _step("tests")["run"]


def test_the_test_image_is_pinned_unprivileged_and_copies_named_paths_only() -> None:
    dockerfile = (_ROOT / "backend/tests/ci_database/Dockerfile.tests").read_text(encoding="utf-8")
    assert re.search(r"^FROM python:3\.12-slim-bookworm@sha256:[0-9a-f]{64}$", dockerfile, re.M)
    assert "USER 65534:65534" in dockerfile
    copies = re.findall(r"^COPY (.+)$", dockerfile, re.M)
    assert not any(c.split()[0] in (".", "./") for c in copies)
    assert "tests/integration" in suite.arguments()
    assert "--ci-database-suite" in suite.arguments()


@pytest.mark.parametrize("code", [0, 1, 3, 5])
def test_the_test_step_reports_the_containers_exit_status(tmp_path: Path, code: int) -> None:
    (tmp_path / "nexus-ci").mkdir()
    (tmp_path / "nexus-ci" / "tester").write_bytes(b"x" * 40)
    fake = f'docker() {{ echo "evidence: tests_passed=1"; return {code}; }}\n'
    result = bootstrap._run(fake + _step("tests")["run"], tmp_path, RUNNER_TEMP=tmp_path.as_posix())
    assert result.returncode == code
    lines = result.stdout.split()
    token = [x for x in lines if x.startswith("::stop-commands::")][0].split("::")[-1]
    assert f"::{token}::" in result.stdout  # commands re-enabled even after a failure
    assert not (tmp_path / "nexus-ci" / "tester").exists()


@pytest.mark.parametrize(("left", "expected"), [("", 0), ("abc", 1)])
def test_disposal_requires_both_containers_gone(tmp_path: Path, left: str, expected: int) -> None:
    (tmp_path / "nexus-ci").mkdir()
    fake = f'docker() {{ echo "$@" >> calls; if [ "$1" = ps ]; then printf "{left}"; fi; }}\n'
    result = bootstrap._run(fake + _step("dispose")["run"], tmp_path, RUNNER_TEMP="nexus-none")
    assert result.returncode == expected, result.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert "rm --force --volumes nexus-ci-tests" in calls
    assert "rm --force --volumes nexus-ci-db" in calls


@pytest.mark.parametrize("accepted", [True, False])
def test_the_activation_check_is_anchored_to_this_source(tmp_path: Path, accepted: bool) -> None:
    reviewed = bootstrap._activation(tmp_path / "work", source=_SOURCE if accepted else None)
    result = bootstrap._run(
        _step("reviewed")["run"],
        tmp_path / "work",
        GITHUB_REF_NAME=f"ci-database/{reviewed}",
        GITHUB_SHA=bootstrap._git(tmp_path / "work", "rev-parse", "HEAD"),
        GITHUB_ENV=(tmp_path / "github.env").as_posix(),
    )
    assert (result.returncode == 0) is accepted, result.stderr
