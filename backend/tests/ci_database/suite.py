"""Entry point of the restricted test container: runs the reviewed suite."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

import pytest


def arguments(extra: Sequence[str] = ()) -> list[str]:
    routes = sorted(p.as_posix() for p in Path("tests").glob("test_*_routes.py"))
    return [
        "-p",
        "no:cacheprovider",
        "-p",
        "tests.ci_database.selection",
        "--ci-database-suite",
        "--tb=short",
        # Capture in memory; only what the tests themselves need is written to /tmp.
        "--capture=sys",
        "-q",
        *extra,
        "tests/integration",
        *routes,
    ]


if __name__ == "__main__":
    raise SystemExit(int(pytest.main(arguments(sys.argv[1:]))))
