"""The inactive database TEST workflow. Parsed; the steps needing neither a
database nor Docker are run with `bash`, with a shell function for Docker."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.ci_database import container_check, suite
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
        "create",
        "inspect",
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
    script = _step("create")["run"]
    command = script[script.index("docker create") :]
    for required in (
        '--network "container:$database"',
        "--user 65534:65534",
        "--read-only",
        "--tmpfs /tmp:rw,noexec,nosuid,nodev,size=256m",
        "--ipc none",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--pids-limit 512",
        "--memory 4g",
    ):
        assert required in command
    forbidden = r"(^|\s)(-v|--volume|--mount|--privileged|--publish|--env-file)\b"
    assert not re.search(forbidden, command)
    assert command.count("--tmpfs") == 1
    assert "docker.sock" not in script and "docker run" not in _steps()[0].split("id: create")[1]
    # Names only: no value is ever written after a variable.
    assert not re.search(r"--env [A-Z_]+=", command)
    given = set(re.findall(r"--env ([A-Z_0-9]+)", command))
    assert given == set(ci_environment("verify")) == set(container_check.PASSED_VARIABLES)


def test_the_tests_start_only_after_verification_and_only_that_container() -> None:
    _, _, steps = _steps()
    order = [s.get("id") for s in steps]
    assert order.index("create") < order.index("inspect") < order.index("tests")
    for step in steps[order.index("create") : order.index("tests")]:
        assert "docker start" not in step["run"] and "docker run" not in step["run"]
    assert "docker start --attach nexus-ci-tests" in _step("tests")["run"]


def test_the_database_is_unpublished_and_the_migrator_retired_before_tests() -> None:
    text, _, _ = _steps()
    assert "--publish 127.0.0.1:55432:55432" in text and "-c port=55432" in text
    assert "docker network disconnect bridge nexus-ci-db" in _step("isolate")["run"]
    assert "run retire" in _step("retire")["run"]
    assert 'rm "$RUNNER_TEMP/nexus-ci/tester"' in _step("create")["run"]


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
    fake = f'docker() {{ echo "evidence: tests_passed=1"; return {code}; }}\n'
    result = bootstrap._run(fake + _step("tests")["run"], tmp_path, RUNNER_TEMP=tmp_path.as_posix())
    assert result.returncode == code
    lines = result.stdout.split()
    token = [x for x in lines if x.startswith("::stop-commands::")][0].split("::")[-1]
    assert f"::{token}::" in result.stdout  # commands re-enabled even after a failure


@pytest.mark.parametrize(
    ("docker_fails_on", "check", "expected"),
    [("", 0, 0), ("", 1, 1), ("inspect nexus-ci-tests", 0, 1), ("exec", 0, 1)],
)
def test_the_verification_step_fails_closed_and_removes_the_raw_files(
    tmp_path: Path, docker_fails_on: str, check: int, expected: int
) -> None:
    fake = (
        f'docker() {{ case "$*" in "{docker_fails_on or "nothing"}"*) return 1;; esac; '
        'echo "SECRET-VALUE"; }\n'
        f"python() {{ return {check}; }}\n"
    )
    result = bootstrap._run(
        fake + _step("inspect")["run"], tmp_path, RUNNER_TEMP=tmp_path.as_posix()
    )
    assert (result.returncode != 0) == bool(expected), result.stderr
    assert "SECRET-VALUE" not in result.stdout + result.stderr
    if not docker_fails_on:
        assert not (tmp_path / "nexus-inspect").exists()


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
