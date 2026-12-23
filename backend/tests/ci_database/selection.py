"""Pytest plugin for the database run: what is selected, and what counts as a pass.

    python -m pytest -p tests.ci_database.selection --ci-database-suite \\
        tests/integration tests/test_*_routes.py

Selection is positive: a test is eligible only if it asks for a database session
and no live provider. The eligible set must equal `manifest.txt`, which is
reviewed like code, so a test cannot appear or disappear unnoticed. A run passes
only if every selected test passed: a skip, an expected failure, a deselection or
a row left in the database fails it.

After adding or removing a database test, regenerate and review the manifest:

    python -m pytest -p tests.ci_database.selection --write-ci-manifest --collect-only -q
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests import isolation
from tests.ci_database import authentication, boundary, cleanup, sessions

MANIFEST = Path(__file__).with_name("manifest.txt")
DATABASE_FIXTURES = frozenset({"db_session", "embedding_db_session"})
LIVE_PROVIDER_FIXTURES = frozenset(
    {
        "sec_http_client",
        "openfigi_http_client",
        "fred_http_client",
        "courtlistener_http_client",
        "fred_api_key",
        "live_llm_provider",
    }
)
# Run last: these commit, so nothing may follow that could see their rows.
COMMITTING_MODULES = ("test_embedding_claim_concurrency.py",)


def is_eligible(fixtures: Sequence[str], *, database_marker: bool) -> bool:
    names = set(fixtures)
    uses_database = database_marker or bool(names & DATABASE_FIXTURES)
    return uses_database and not names & LIVE_PROVIDER_FIXTURES


def read_manifest(path: Path = MANIFEST) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line and not line.startswith("#")]


def selection_problems(eligible: Sequence[str], manifest: Sequence[str]) -> list[str]:
    problems = []
    if not manifest:
        problems.append("the reviewed manifest is empty")
    if len(set(manifest)) != len(manifest):
        problems.append("the manifest repeats a test")
    missing, unexpected = set(manifest) - set(eligible), set(eligible) - set(manifest)
    for label, names in (("not collected", missing), ("not reviewed", unexpected)):
        if names:
            shown = ", ".join(sorted(names)[:5])
            problems.append(f"{len(names)} test(s) {label}: {shown}")
    return problems


def outcome_problems(selected: int, passed: int, not_passed: Sequence[str]) -> list[str]:
    problems = []
    if selected == 0:
        problems.append("no test was selected")
    if not_passed:
        problems.append(f"{len(not_passed)} skipped or expected-failure: {not_passed[0]}")
    if passed != selected:
        problems.append(f"{passed} passed of {selected} selected")
    return problems


def _preflight() -> None:
    """Nothing is collected, let alone run, until both checks pass."""
    env = isolation.guard_environment()
    try:
        boundary.verify_boundary(env)
    except boundary.BoundaryError as exc:
        raise pytest.UsageError(f"the test process is not isolated: {exc}") from None
    try:
        authentication.preflight(env)
    except authentication.AuthenticationError as exc:
        raise pytest.UsageError(f"authentication preflight failed: {exc}") from None
    except Exception as exc:  # noqa: BLE001 - only the type is safe to show
        raise pytest.UsageError(f"authentication preflight failed: {type(exc).__name__}") from None


def _eligible(item: Any) -> bool:
    marked = item.get_closest_marker("requires_database") is not None
    return is_eligible(item.fixturenames, database_marker=marked)


class Suite:
    def __init__(self) -> None:
        self.selected: set[str] = set()
        self.passed: set[str] = set()
        self.not_passed: list[str] = []

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list[Any]) -> None:
        env = isolation.guard_environment()
        if env.get(isolation.LIVE_PROVIDERS_ENV, "") not in ("", "0"):
            raise pytest.UsageError("live providers must not be enabled for the database suite")
        eligible = [item for item in items if _eligible(item)]
        problems = selection_problems([i.nodeid for i in eligible], read_manifest())
        if problems:
            raise pytest.UsageError("database test selection refused: " + "; ".join(problems))
        eligible.sort(key=lambda i: i.nodeid.split("::")[0].endswith(COMMITTING_MODULES))
        self.selected = {i.nodeid for i in eligible}
        config.hook.pytest_deselected(items=[i for i in items if i.nodeid not in self.selected])
        items[:] = eligible

    def pytest_sessionstart(self, session: pytest.Session) -> None:
        if session.config.option.collectonly:
            return
        _preflight()

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.skipped or hasattr(report, "wasxfail"):
            self.not_passed.append(report.nodeid)
        elif report.when == "call" and report.passed:
            self.passed.add(report.nodeid)
        elif report.failed:
            self.passed.discard(report.nodeid)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        if session.config.option.collectonly:
            return
        passed = len(self.passed - set(self.not_passed))
        problems = outcome_problems(len(self.selected), passed, self.not_passed)
        problems += _leftover_rows()
        print("\nevidence: authentication_preflight=passed")  # or no test would have run
        print(f"evidence: tests_selected={len(self.selected)}")
        print(f"evidence: tests_passed={passed}")
        print(f"evidence: tests_skipped={len(set(self.not_passed))}")
        if problems:
            print("database suite failed: " + "; ".join(problems))
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        else:
            print("evidence: database_left_empty=yes")


def _leftover_rows() -> list[str]:
    """Every test rolls back or removes its rows, so the database ends empty."""
    try:
        with sessions.verified_engine(isolation.guard_environment()) as engine:
            with sessions.Session(bind=engine) as session:
                left = cleanup.remaining_rows(session)
    except Exception as exc:  # noqa: BLE001 - only the type is safe to show
        return [f"leftover rows could not be checked ({type(exc).__name__})"]
    return [f"rows left behind in {', '.join(sorted(left))}"] if left else []


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("ci-database")
    group.addoption("--ci-database-suite", action="store_true", help="run the reviewed suite")
    group.addoption("--write-ci-manifest", action="store_true", help="regenerate the manifest")


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("--ci-database-suite"):
        if os.environ.get("PYTEST_XDIST_WORKER"):
            raise pytest.UsageError("the database suite runs serially")
        config.pluginmanager.register(Suite(), "ci-database-suite")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[Any]) -> None:
    if config.getoption("--write-ci-manifest"):
        names = sorted(item.nodeid for item in items if _eligible(item))
        header = "# Reviewed database tests. Regenerate: see tests/ci_database/selection.py\n"
        MANIFEST.write_text(header + "\n".join(names) + "\n", encoding="utf-8", newline="\n")
