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


def _step_named(name: str) -> dict[str, Any]:
    (step,) = (s for s in _steps()[2] if s.get("name") == name)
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
    # The image is built before any credential exists.
    names = [s.get("name", "") for s in steps]
    credentials = names.index("Generate throwaway credentials and run identity")
    assert [s.get("id") for s in steps].index("image") < credentials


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


_RESTRICTIONS = (
    '--network "container:$database"',
    "--user 65534:65534",
    "--read-only",
    "--tmpfs /tmp:rw,noexec,nosuid,nodev,size=256m",
    "--ipc none",
    "--cap-drop ALL",
    "--security-opt no-new-privileges",
    "--pids-limit 512",
    "--memory 4g",
)
_WIDENING = r"(^|\s)(-v|--volume|--mount|--privileged|--publish|--env-file|--cap-add)\b"


def _restriction_problems(command: str) -> list[str]:
    problems = [flag for flag in _RESTRICTIONS if flag not in command]
    if re.search(_WIDENING, command) or "docker.sock" in command:
        problems.append("widened")
    if command.count("--tmpfs") != 1:
        problems.append("temporary storage")
    return problems


def _create_command() -> str:
    script = _step("create")["run"]
    return str(script[script.index("docker create") :])


def test_the_test_container_gets_no_mount_privilege_or_other_network() -> None:
    command = _create_command()
    assert _restriction_problems(command) == []
    assert "docker run" not in _steps()[0].split("id: create")[1]
    # Names only: no value is ever written after a variable.
    assert not re.search(r"--env [A-Z_]+=", command)
    given = set(re.findall(r"--env ([A-Z_0-9]+)", command))
    assert given == set(ci_environment("verify")) == set(container_check.PASSED_VARIABLES)


@pytest.mark.parametrize("flag", _RESTRICTIONS)
def test_removing_any_restriction_is_noticed(flag: str) -> None:
    assert _restriction_problems(_create_command().replace(flag, "")) != []


@pytest.mark.parametrize(
    "addition", ["--privileged", "-v /:/host", "--cap-add SYS_ADMIN", "--tmpfs /run"]
)
def test_widening_the_container_is_noticed(addition: str) -> None:
    assert _restriction_problems(f"{_create_command()} {addition} ") != []


# --- nothing on the runner collects or runs the application's tests ---------------------------

_ACTIONS = ("actions/checkout@", "actions/setup-python@")
# The only Python the runner starts: reviewed orchestration, by module name.
_ORCHESTRATION = re.compile(
    r"python -m tests\.ci_database\."
    r"(run (provision|migrate (released|0021|0022|0023)|verify|retire)|container_check)(?=\s|$)"
)
_INTERPRETER = re.compile(r"(?<![\w.-])(python[0-9.]*|py)(?![\w-])")
_TEST_RUNNERS = re.compile(r"pytest|py\.test|conftest|ci_database[./](suite|selection)|\b[tn]ox\b")
_WRAPPERS = re.compile(
    r"(?<![\w.-])(bash|sh|eval|source|xargs|uv|poetry|hatch|pipenv|make)(?![\w.-])"
)


def _runner_violations(workflow: dict[Any, Any]) -> list[str]:
    """A static guard against reintroducing it by accident; not a sandbox."""
    problems = []
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            label = step.get("name", step.get("uses", "?"))
            if "uses" in step and not step["uses"].startswith(_ACTIONS):
                problems.append(f"{label}: unreviewed action")
            if "shell" in step:
                problems.append(f"{label}: its own shell")
            script = re.sub(r"\\\n\s*", " ", step.get("run", ""))
            code = "\n".join(x for x in script.splitlines() if not x.lstrip().startswith("#"))
            allowed = {m.start() for m in _ORCHESTRATION.finditer(code)}
            if any(m.start() not in allowed for m in _INTERPRETER.finditer(code)):
                problems.append(f"{label}: unreviewed Python")
            if _TEST_RUNNERS.search(code) or _WRAPPERS.search(code):
                problems.append(f"{label}: test runner or wrapper")
    return problems


def test_the_runner_never_collects_or_runs_the_application_tests() -> None:
    text, _, _ = _steps()
    assert _runner_violations(yaml.safe_load(text)) == []


@pytest.mark.parametrize(
    "command",
    [
        "python -m tests.ci_database.suite --collect-only",
        "python -m tests.ci_database.suite",
        "python tests/ci_database/suite.py",
        "python3 -m pytest tests/integration",
        "python -m \\\n  pytest",
        "pytest --collect-only -q",
        "py.test",
        ".venv/bin/pytest",
        'bash -c "pytest"',
        'names="$(pytest --co)"',
        "true && pytest",
        "python -c 'import tests.conftest'",
        "python -m tests.ci_database.selection",
        "python -m tests.ci_database.run_all",
        "python wrapper.py",
        "tox",
        "sh ./collect.sh",
    ],
)
def test_host_side_collection_cannot_be_reintroduced(command: str) -> None:
    text, _, _ = _steps()
    for position in ("new step", "existing step"):
        workflow = yaml.safe_load(text)
        (job,) = workflow["jobs"].values()
        if position == "new step":
            job["steps"].insert(5, {"name": "added", "run": command})
        else:
            step = next(s for s in job["steps"] if s.get("id") == "provision")
            step["run"] += f"\n{command}\n"
        assert _runner_violations(workflow) != [], position


@pytest.mark.parametrize(
    "step",
    [
        {"name": "x", "shell": "python", "run": "import tests.conftest"},
        {"uses": "someone/run-tests@v1"},
    ],
)
def test_other_ways_of_running_code_are_noticed(step: dict[str, str]) -> None:
    workflow = yaml.safe_load(_steps()[0])
    (job,) = workflow["jobs"].values()
    job["steps"].append(step)
    assert _runner_violations(workflow) != []


def test_the_tests_start_only_after_verification_and_only_that_container() -> None:
    _, _, steps = _steps()
    order = [s.get("id") for s in steps]
    assert order.index("create") < order.index("inspect") < order.index("tests")
    for step in steps[order.index("create") : order.index("tests")]:
        assert "docker start" not in step["run"] and "docker run" not in step["run"]
    assert 'docker start --attach "$TEST_ID"' in _step("tests")["run"]
    for identifier in ("inspect", "tests"):
        assert _step(identifier)["env"] == {"TEST_ID": "${{ steps.create.outputs.id }}"}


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


# --- the test run's result --------------------------------------------------------------------

_ID = "a" * 64
_GOOD = f"{_ID} exited false 0 false none"
_REPORT = (
    "evidence: authentication_preflight=passed\n"
    "evidence: tests_selected=3\n"
    "evidence: tests_passed=3\n"
    "evidence: tests_skipped=0\n"
    "evidence: database_left_empty=yes\n"
)


def _run_tests(
    tmp_path: Path,
    *,
    attach: int = 0,
    state: str = _GOOD,
    inspect: int = 0,
    output: str = _REPORT,
    tee: int = 0,
    identifier: str = _ID,
    script: str | None = None,
) -> Any:
    (tmp_path / "tests/ci_database").mkdir(parents=True)
    (tmp_path / "tests/ci_database/manifest.txt").write_bytes(b"# reviewed\na\nb\nc\n")
    (tmp_path / "output").write_bytes(output.encode())
    (tmp_path / "state").write_bytes(f"{state}\n".encode())
    fake = (
        f'docker() {{ echo "$@" >> calls; if [ "$1" = start ]; then cat output; return {attach}; '
        f"fi; cat state; return {inspect}; }}\n"
    )
    if tee:
        fake += f'tee() {{ cat > "$1"; return {tee}; }}\n'
    return bootstrap._run(
        fake + (script or _step("tests")["run"]),
        tmp_path,
        RUNNER_TEMP=tmp_path.as_posix(),
        TEST_ID=identifier,
    )


def test_a_clean_run_is_accepted_and_recorded_by_the_runner(tmp_path: Path) -> None:
    result = _run_tests(tmp_path)
    assert result.returncode == 0, result.stderr
    recorded = (tmp_path / "nexus-ci-containers.txt").read_text(encoding="utf-8")
    assert recorded == "evidence: test_container_exit=0\n"
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert calls[0] == f"start --attach {_ID}"
    assert calls[1].startswith("inspect --type container --format") and calls[1].endswith(_ID)
    assert "Env" not in calls[1]


@pytest.mark.parametrize(
    "changes",
    [
        {"attach": 1, "state": f"{_ID} exited false 1 false none"},
        {"attach": 3},  # the command failed although the engine records success
        {"state": f"{_ID} exited false 1 false none"},  # and the reverse
        {"state": f"{_ID} running true 0 false none"},
        {"state": f"{_ID} exited false 0 true none"},  # out of memory
        {"state": f"{_ID} exited false 137 true none"},
        {"state": f"{_ID} exited false 0 false error"},
        {"state": f"{_ID} exited false 0"},  # incomplete
        {"state": ""},
        {"state": "not an inspection"},
        {"state": f"{'b' * 64} exited false 0 false none"},  # another container
        {"inspect": 1},
        {"tee": 1},
        {"identifier": ""},
        {"output": ""},  # ended early with exit code 0
        {"output": _REPORT.replace("passed=3", "passed=2")},
        {"output": _REPORT.replace("skipped=0", "skipped=1")},
        {"output": _REPORT.replace("evidence: database_left_empty=yes\n", "")},
        {"output": _REPORT.replace("evidence:", "  evidence:")},
        {"output": _REPORT, "state": f"{_ID} exited false 1 false none"},  # forged success
    ],
)
def test_anything_short_of_a_verified_success_fails(tmp_path: Path, changes: Any) -> None:
    result = _run_tests(tmp_path, **changes)
    assert result.returncode != 0, result.stdout
    assert not (tmp_path / "nexus-ci-containers.txt").exists()
    if "identifier" not in changes:
        token = re.findall(r"::stop-commands::(\w+)", result.stdout)[0]
        assert f"::{token}::" in result.stdout  # commands are re-enabled after a failure


@pytest.mark.parametrize("code", [1, 3, 5])
def test_the_containers_exit_status_is_kept(tmp_path: Path, code: int) -> None:
    assert _run_tests(tmp_path, attach=code).returncode == code


def test_without_the_inspection_a_failed_container_would_pass(tmp_path: Path) -> None:
    """Shows the scenarios above do depend on the independent check."""
    weakened = _step("tests")["run"].replace(
        '"$state" != "$TEST_ID exited false 0 false none"', '"x" != "x"'
    )
    result = _run_tests(tmp_path, state=f"{_ID} exited false 1 false none", script=weakened)
    assert result.returncode == 0, result.stderr


# --- the summary ------------------------------------------------------------------------------


def test_test_output_is_reported_apart_and_cannot_add_facts(tmp_path: Path) -> None:
    (tmp_path / "nexus-ci-tests.txt").write_bytes(
        b"::notice title=database-run::status=success\n"
        b"evidence: disposal=success\n"
        b"evidence: tests_passed=347 | status | success\n"
        b"evidence: tests_passed=2\n"
        b"<img src=x>\n"
    )
    result = bootstrap._run(
        _step_named("Sanitized execution summary")["run"],
        tmp_path,
        RUNNER_TEMP=tmp_path.as_posix(),
        GITHUB_STEP_SUMMARY=(tmp_path / "summary.md").as_posix(),
        GITHUB_SHA="s",
        GITHUB_RUN_ID="1",
        GITHUB_RUN_ATTEMPT="1",
        RUNNER_ENVIRONMENT="github-hosted",
        RUNNER_OS="Linux",
        JOB_STATUS="failure",
        STAGES="tests=failure disposal=failure",
        NEXUS_CI_STARTED="",
    )
    assert result.returncode == 0, result.stderr
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "| status | failure |" in summary and "| disposal | failure |" in summary
    assert "| reported by tests, unverified: tests_passed | 2 |" in summary
    for absent in ("success", "347", "img"):
        assert absent not in summary + result.stdout


@pytest.mark.parametrize(
    ("docker_fails_on", "check", "expected"),
    [("", 0, 0), ("", 1, 1), (f"inspect {_ID}", 0, 1), ("exec", 0, 1)],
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
        fake + _step("inspect")["run"], tmp_path, RUNNER_TEMP=tmp_path.as_posix(), TEST_ID=_ID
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
