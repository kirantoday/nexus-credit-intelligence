"""Checks of the inactive workflow source. It is parsed, and the steps that need
neither a database nor Docker are run with `bash` in a temporary directory."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.ci_database import profile
from tests.unit.ci_database_support import ci_environment

_ROOT = Path(__file__).resolve().parents[3]
_TEMPLATE = _ROOT / "docs" / "proposed" / "10D-ci-database-workflow.yml.template"
_WORKFLOWS = _ROOT / ".github" / "workflows"


def _template() -> tuple[str, dict[Any, Any]]:
    source = _TEMPLATE.read_text(encoding="utf-8")
    return source, yaml.safe_load(source)


def test_the_only_database_workflow_is_the_reviewed_copy() -> None:
    # On an activation commit exactly one database workflow exists, and it is
    # byte for byte the reviewed test source. Ordinary branches carry neither.
    assert sorted(p.name for p in _WORKFLOWS.iterdir()) == ["ci.yml", "database-integration.yml"]
    reviewed = _TEMPLATE.with_name("10D-ci-database-tests-workflow.yml.template")
    assert (_WORKFLOWS / "database-integration.yml").read_bytes() == reviewed.read_bytes()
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
    assert code.count("::add-mask::") == 3  # every password, the nonce and the marker
    assert code.index('"::add-mask::$password"') < code.index('> "$RUNNER_TEMP/nexus-ci/$role"')
    assert code.index('"::add-mask::$nonce"') < code.index('echo "NEXUS_CI_SERVER_NONCE=$nonce"')
    for forbidden in ("set -x", "xtrace", "docker logs", "docker inspect", "upload-artifact"):
        assert forbidden not in code


def test_the_image_and_actions_are_pinned_and_the_port_is_loopback_only() -> None:
    source, workflow = _template()
    (job,) = workflow["jobs"].values()
    assert re.fullmatch(
        r"pgvector/pgvector:0\.8\.7-pg17@sha256:[0-9a-f]{64}", job["env"]["NEXUS_PG_IMAGE"]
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
    disposal, summary = job["steps"][-2:]
    assert (disposal["id"], disposal["if"], summary["if"]) == ("dispose", "always()", "always()")
    # Nothing else may run after a failure.
    assert not any("if" in step for step in job["steps"][:-2])
    assert "pytest" not in "".join(step.get("run", "") for step in job["steps"])


def test_the_template_supplies_exactly_what_the_profile_requires() -> None:
    source, workflow = _template()
    (job,) = workflow["jobs"].values()
    supplied = set(job["env"]) | set(re.findall(r"(NEXUS_CI_[A-Z_]+)=", source))
    needed = {n for n in ci_environment("provision") if n.startswith("NEXUS_")}
    assert needed <= supplied


def test_only_a_newly_created_branch_and_a_first_attempt_can_run() -> None:
    _, workflow = _template()
    (job,) = workflow["jobs"].values()
    assert "github.event.created" in job["if"]
    assert "github.run_attempt == '1'" in job["if"]
    assert workflow["concurrency"] == {"group": "database-integration", "cancel-in-progress": False}


# --- running the steps that need neither a database nor Docker --------------------------------


def _bash() -> str:
    # On Windows, the `bash` next to Git: never the Windows Subsystem launcher.
    if os.name == "nt":
        git = shutil.which("git")
        parents = list(Path(git).resolve().parents)[:3] if git else []
        found = [p / "bin" / "bash.exe" for p in parents if (p / "bin" / "bash.exe").exists()]
        assert found, "Git's bash is required"
        return str(found[0])
    found_on_path = shutil.which("bash")
    assert found_on_path, "bash is required"
    return found_on_path


def _script(identifier: str | None = None, *, name: str = "") -> str:
    _, workflow = _template()
    (job,) = workflow["jobs"].values()
    (step,) = (s for s in job["steps"] if s.get("id") == identifier and name in s.get("name", ""))
    return str(step["run"])


def _run(script: str, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_bash(), "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=cwd,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


_ACTIVE = ".github/workflows/database-integration.yml"
_GUARD_TEST = "backend/tests/unit/test_ci_database_workflow.py"
_SOURCE = "docs/proposed/10D-ci-database-workflow.yml.template"
_TOOL = "backend/tests/ci_database/verify.py"


def _git(repository: Path, *arguments: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.test"]
    done = subprocess.run(
        ["git", *identity, "-c", "core.autocrlf=false", *arguments],
        cwd=repository,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _write(repository: Path, path: str, content: str) -> None:
    target = repository / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content.encode())


def _activation(repository: Path, change: str = "", source: str | None = _SOURCE) -> str:
    """A tiny repository: the reviewed commit, then the activation on top, with
    one optional departure from the contract. Returns the reviewed commit."""
    repository.mkdir(exist_ok=True)
    _git(repository, "init", "-q")
    source = source or _SOURCE
    _write(repository, source, "reviewed\n")
    _write(repository, _GUARD_TEST, "before\n")
    _write(repository, _TOOL, "reviewed\n")
    if change == "workflow already present":
        _write(repository, _ACTIVE, "old\n")
    _git(repository, "add", "-A")
    _git(repository, "commit", "-qm", "reviewed")
    reviewed = _git(repository, "rev-parse", "HEAD")

    if change == "workflow is a renamed tool":
        # Same bytes as the source, so rename detection would pair them.
        (repository / ".github/workflows").mkdir(parents=True)
        (repository / _TOOL).rename(repository / _ACTIVE)
    elif change != "no workflow":
        _write(repository, _ACTIVE, "altered\n" if change == "altered" else "reviewed\n")
    _write(repository, _GUARD_TEST, "after\n")
    if change in ("application file", "tooling", "template"):
        path = {"application file": "backend/app/main.py", "tooling": _TOOL, "template": source}
        _write(repository, path[change], "changed\n")
    if change == "deletion":
        (repository / _TOOL).unlink()
    _git(repository, "add", "-A")
    if change == "executable workflow":
        _git(repository, "update-index", "--chmod=+x", _ACTIVE)
    if change == "executable guard test":
        _git(repository, "update-index", "--chmod=+x", _GUARD_TEST)
    if change == "symbolic link":
        blob = _git(repository, "rev-parse", f":{_ACTIVE}")
        _git(repository, "update-index", "--cacheinfo", f"120000,{blob},{_ACTIVE}")
    _git(repository, "commit", "-qm", "activate")

    if change == "second commit":
        _write(repository, _GUARD_TEST, "again\n")
        _git(repository, "commit", "-qam", "again")
    if change in ("merge", "reviewed is the second parent"):
        tree = _git(repository, "rev-parse", "HEAD^{tree}")
        side = _git(repository, "commit-tree", tree, "-p", reviewed, "-m", "side")
        parents = [reviewed, side] if change == "merge" else [side, reviewed]
        merged = _git(
            repository, "commit-tree", tree, "-p", parents[0], "-p", parents[1], "-m", "merge"
        )
        _git(repository, "update-ref", "HEAD", merged)
    return reviewed


def _check_commit(
    repository: Path, branch: str, *, sha: str | None = None
) -> subprocess.CompletedProcess[str]:
    return _run(
        _script("reviewed"),
        repository,
        GITHUB_REF_NAME=branch,
        GITHUB_SHA=sha or _git(repository, "rev-parse", "HEAD"),
        GITHUB_ENV=(repository.parent / "github.env").as_posix(),
    )


def test_a_valid_single_parent_activation_is_accepted(tmp_path: Path) -> None:
    reviewed = _activation(tmp_path / "work")
    result = _check_commit(tmp_path / "work", f"ci-database/{reviewed}")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "change",
    [
        "application file",
        "tooling",
        "template",
        "altered",
        "deletion",
        "workflow is a renamed tool",
        "no workflow",
        "workflow already present",
        "executable workflow",
        "executable guard test",
        "symbolic link",
        "second commit",
        "merge",
        "reviewed is the second parent",
    ],
)
def test_any_departure_from_the_activation_contract_is_refused(tmp_path: Path, change: str) -> None:
    reviewed = _activation(tmp_path / "work", change)
    result = _check_commit(tmp_path / "work", f"ci-database/{reviewed}")
    assert result.returncode != 0, change


@pytest.mark.parametrize("name", ["ci-database/first-run", "ci-database/" + "a" * 40])
def test_a_malformed_or_unrelated_branch_name_is_refused(tmp_path: Path, name: str) -> None:
    _activation(tmp_path / "work")
    assert _check_commit(tmp_path / "work", name).returncode != 0


def test_a_checkout_other_than_the_pushed_commit_is_refused(tmp_path: Path) -> None:
    reviewed = _activation(tmp_path / "work")
    result = _check_commit(tmp_path / "work", f"ci-database/{reviewed}", sha=reviewed)
    assert result.returncode != 0


@pytest.mark.parametrize(("depth", "accepted"), [("1", False), ("2", True)])
def test_the_checkout_depth_must_include_the_parent(
    tmp_path: Path, depth: str, accepted: bool
) -> None:
    reviewed = _activation(tmp_path / "work")
    source = (tmp_path / "work").as_uri()
    _git(tmp_path, "clone", "-q", "--depth", depth, source, "shallow")
    result = _check_commit(tmp_path / "shallow", f"ci-database/{reviewed}")
    assert (result.returncode == 0) is accepted, result.stderr


def test_the_checkout_fetches_the_parent_commit() -> None:
    _, workflow = _template()
    (job,) = workflow["jobs"].values()
    (checkout,) = (s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"] == {"persist-credentials": False, "fetch-depth": 2}


def _summary(tmp_path: Path, status: str, stages: str, evidence: str | None) -> str:
    if evidence is not None:
        (tmp_path / "nexus-ci-evidence.txt").write_bytes(evidence.encode())
    result = _run(
        _script(name="Sanitized"),
        tmp_path,
        RUNNER_TEMP=tmp_path.as_posix(),
        GITHUB_STEP_SUMMARY=(tmp_path / "summary.md").as_posix(),
        GITHUB_SHA="f" * 40,
        GITHUB_RUN_ID="7",
        GITHUB_RUN_ATTEMPT="1",
        RUNNER_ENVIRONMENT="github-hosted",
        RUNNER_OS="Linux",
        JOB_STATUS=status,
        STAGES=stages,
        NEXUS_CI_DB_MARKER="nexus-disposable:" + "A1" * 16,
    )
    assert result.returncode == 0, result.stderr
    written = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "nexus-disposable" not in written + result.stdout
    return written + result.stdout


def test_a_failed_run_reports_failed_and_skipped_stages_and_no_evidence(tmp_path: Path) -> None:
    out = _summary(tmp_path, "failure", "released_0020=failure draft_0021=skipped", None)
    assert "| status | failure |" in out and "| draft_0021 | skipped |" in out
    assert "| released_0020 | failure |" in out and "::notice title=database-stages::" in out
    for claim in ("final_revision", "schema_preflight", "server_version_num", "success"):
        assert claim not in out


def test_a_verified_run_reports_only_the_evidence_lines(tmp_path: Path) -> None:
    evidence = "evidence: final_revision=0023\nverify: ok\nnoise password=x\n"
    out = _summary(tmp_path, "success", "verify=success", evidence)
    assert "| final_revision | 0023 |" in out and "| verify | success |" in out
    assert "noise" not in out


@pytest.mark.parametrize(("left_behind", "expected"), [("", 0), ("abc123", 1)])
def test_disposal_fails_visibly_if_the_container_remains(
    tmp_path: Path, left_behind: str, expected: int
) -> None:
    (tmp_path / "nexus-ci").mkdir()
    (tmp_path / "nexus-ci" / "tester").write_bytes(b"x")
    # A shell function stands in for Docker; no Docker command is run.
    fake = f'docker() {{ if [ "$1" = ps ]; then printf "{left_behind}"; fi; }}\n'
    result = _run(fake + _script("dispose"), tmp_path, RUNNER_TEMP=tmp_path.as_posix())
    assert result.returncode == expected, result.stderr
    assert not (tmp_path / "nexus-ci").exists()
