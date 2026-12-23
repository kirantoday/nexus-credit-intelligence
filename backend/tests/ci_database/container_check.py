"""The runner's own check of the two containers, before the tests are started.

The workflow creates the test container without starting it, writes what Docker
reports about it into a directory, and starts it only if this passes. The checks
read the effective configuration, not the command that asked for it.

The files hold environment values, including the test role's password. Only
names and fixed messages are ever printed; the workflow deletes the directory.

    python -m tests.ci_database.container_check DIRECTORY
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

TEST_NAME = "/nexus-ci-tests"
DATABASE_NAME = "/nexus-ci-db"
USER = "65534:65534"
ENTRYPOINT = ["python", "-m", "tests.ci_database.suite"]
TMPFS_OPTIONS = frozenset({"rw", "noexec", "nosuid", "nodev", "size=256m"})
MEMORY_BYTES = 4 * 1024**3
PIDS_LIMIT = 512

# What the workflow passes in, by name.
PASSED_VARIABLES = frozenset(
    {
        "NEXUS_ALLOW_EPHEMERAL_CI_DB",
        "CI",
        "GITHUB_ACTIONS",
        "RUNNER_ENVIRONMENT",
        "RUNNER_OS",
        "GITHUB_REPOSITORY",
        "GITHUB_EVENT_NAME",
        "GITHUB_REF",
        "GITHUB_WORKFLOW_REF",
        "GITHUB_RUN_ID",
        "GITHUB_RUN_ATTEMPT",
        "NEXUS_CI_DB_HOST",
        "NEXUS_CI_DB_PORT",
        "NEXUS_CI_DB_NAME",
        "NEXUS_CI_DB_CONFIRM",
        "NEXUS_CI_DB_MARKER",
        "NEXUS_CI_SERVER_NONCE",
        "NEXUS_CI_TESTER_PASSWORD",
    }
)

# Settings that must be empty: each would widen what the container can reach.
_EMPTY = (
    "CapAdd",
    "Binds",
    "Devices",
    "DeviceRequests",
    "DeviceCgroupRules",
    "VolumesFrom",
    "GroupAdd",
    "ExtraHosts",
    "Links",
    "PortBindings",
    "PublishAllPorts",
    "Privileged",
    "PidMode",
    "UTSMode",
    "UsernsMode",
    "Sysctls",
    "VolumeDriver",
    "Mounts",
)


def _names(entries: Sequence[str]) -> set[str]:
    return {entry.split("=", 1)[0] for entry in entries}


def tester_problems(
    container: Mapping[str, Any], *, image: Mapping[str, Any], database_id: str
) -> list[str]:
    host, config = container["HostConfig"], container["Config"]
    problems = []

    def require(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    require(container["Name"] == TEST_NAME, "unexpected test container name")
    require(container["State"]["Status"] == "created", "the test container has already started")
    require(container["Image"] == image["Id"], "not the image built by this run")
    require(config["User"] == USER, "not the unprivileged user")
    require(config["Entrypoint"] == ENTRYPOINT, "unexpected entry point")
    require(not config.get("Cmd"), "unexpected command arguments")
    require(not config.get("Volumes"), "the image declares a volume")
    for name in _EMPTY:
        require(not host.get(name), f"{name} is set")
    require(not container.get("Mounts"), "a mount is attached")
    require(host.get("ReadonlyRootfs") is True, "the root filesystem is writable")
    require("ALL" in (host.get("CapDrop") or []), "capabilities are not all dropped")
    security = set(host.get("SecurityOpt") or [])
    require(
        bool(security & {"no-new-privileges", "no-new-privileges:true"}),
        "privilege escalation is not disabled",
    )
    require(not any("unconfined" in option for option in security), "a confinement is disabled")
    require(host.get("IpcMode") == "none", "unexpected IPC mode")
    require(host.get("CgroupnsMode") in ("", "private", None), "shares the host cgroup namespace")
    require(host.get("PidsLimit") == PIDS_LIMIT, "unexpected process limit")
    require(host.get("Memory") == MEMORY_BYTES, "unexpected memory limit")
    tmpfs = host.get("Tmpfs") or {}
    require(
        set(tmpfs) == {"/tmp"} and set(tmpfs["/tmp"].split(",")) == TMPFS_OPTIONS,
        "temporary storage is not the single approved /tmp",
    )
    require(
        host.get("NetworkMode") == f"container:{database_id}",
        "not joined to this run's database network namespace",
    )
    allowed = _names(image["Config"].get("Env") or []) | PASSED_VARIABLES
    present = _names(config.get("Env") or [])
    for name in sorted(present - allowed):
        problems.append(f"unexpected variable {name}")
    for name in sorted(PASSED_VARIABLES - present):
        problems.append(f"missing variable {name}")
    return problems


def database_problems(
    database: Mapping[str, Any], *, pinned_image: str, route: str, ipv6_route: str
) -> list[str]:
    host = database["HostConfig"]
    problems = []
    if database["Name"] != DATABASE_NAME:
        problems.append("unexpected database container name")
    if database["State"]["Status"] != "running":
        problems.append("the database container is not running")
    if database["Config"]["Image"] != pinned_image:
        problems.append("the database is not the pinned image")
    # The image declares a volume for its data directory; the tmpfs must cover it.
    binds = any(m.get("Type") == "bind" for m in database.get("Mounts") or [])
    if host.get("Privileged") or host.get("Binds") or binds:
        problems.append("the database container has host access")
    if "/var/lib/postgresql/data" not in (host.get("Tmpfs") or {}):
        problems.append("the database files are not held in memory")
    if database["NetworkSettings"].get("Networks"):
        problems.append("the database is still attached to a network")
    if any(database["NetworkSettings"].get("Ports", {}).values()):
        problems.append("a database port is still published")
    # Read from inside the running namespace the test container will share.
    if not route.strip() or len(route.strip().splitlines()) != 1:
        problems.append("the namespace has an IPv4 route or could not be read")
    # Empty when IPv6 is off; a failed read stops the workflow step before this.
    if any(line.split()[-1] != "lo" for line in ipv6_route.strip().splitlines()):
        problems.append("the namespace has an IPv6 route")
    return problems


def _one(path: Path) -> Any:
    (entry,) = json.loads(path.read_text(encoding="utf-8"))
    return entry


def check(directory: Path, *, pinned_image: str) -> list[str]:
    """Anything missing or malformed is a problem, never a pass."""
    try:
        image = _one(directory / "image.json")
        container = _one(directory / "container.json")
        database = _one(directory / "database.json")
        route = (directory / "route").read_text(encoding="utf-8")
        ipv6_route = (directory / "ipv6_route").read_text(encoding="utf-8")
        return database_problems(
            database, pinned_image=pinned_image, route=route, ipv6_route=ipv6_route
        ) + tester_problems(container, image=image, database_id=database["Id"])
    except Exception as exc:  # noqa: BLE001 - the content holds a password
        return [f"the inspection could not be read ({type(exc).__name__})"]


def main(argv: Sequence[str], env: Mapping[str, str]) -> int:
    pinned = env.get("NEXUS_PG_IMAGE", "")
    if len(argv) != 1 or not pinned:
        print("usage: container_check DIRECTORY, with NEXUS_PG_IMAGE set", file=sys.stderr)
        return 2
    problems = check(Path(argv[0]), pinned_image=pinned)
    for problem in problems:
        print(f"refused: {problem}", file=sys.stderr)
    if not problems:
        print("evidence: container_verification=passed")
    return 1 if problems else 0


if __name__ == "__main__":
    import os

    raise SystemExit(main(sys.argv[1:], os.environ))
