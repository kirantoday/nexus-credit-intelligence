"""What the test process must not have, checked from inside it.

The workflow builds the boundary (an unprivileged container with no mounts and
only loopback networking). These checks refuse to run the suite if it is not
there; they do not create it, and they are not a defence against code that sets
out to remove them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from tests.ci_database.profile import PASSWORD_ENV, TESTER_ROLE

_FORBIDDEN_PATHS = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/var/run/containerd/containerd.sock",
    "/home/runner",
)
# Credentials of the runner and of other roles. Names only are ever reported.
_FORBIDDEN_VARIABLES = (
    "GITHUB_TOKEN",
    "ACTIONS_RUNTIME_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "GITHUB_ENV",
    "GITHUB_OUTPUT",
    "DOCKER_HOST",
    *(name for role, name in PASSWORD_ENV.items() if role != TESTER_ROLE),
)


class BoundaryError(Exception):
    """The process is less restricted than the reviewed design."""


def _read(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def boundary_problems(
    env: Mapping[str, str],
    *,
    read: Callable[[str], str] = _read,
    exists: Callable[[str], bool] = lambda path: Path(path).exists(),
) -> list[str]:
    """Empty only if every property can be shown. Anything unreadable counts."""
    problems = [f"{name} is set" for name in _FORBIDDEN_VARIABLES if env.get(name, "").strip()]
    problems += [f"{path} is present" for path in _FORBIDDEN_PATHS if exists(path)]
    try:
        status = dict(
            line.split(":", 1) for line in read("/proc/self/status").splitlines() if ":" in line
        )
        if "0" in status["Uid"].split():
            problems.append("running as root")
        if int(status["CapEff"], 16) != 0:
            problems.append("holds Linux capabilities")
        if status["NoNewPrivs"].strip() != "1":
            problems.append("privilege escalation is not disabled")
        # Any IPv4 route means an interface other than loopback is connected.
        if len([line for line in read("/proc/net/route").splitlines()[1:] if line.strip()]):
            problems.append("an IPv4 network route exists")
        ipv6 = [line.split()[-1] for line in read("/proc/net/ipv6_route").splitlines() if line]
        if any(interface != "lo" for interface in ipv6):
            problems.append("an IPv6 network route exists")
        root = [f for f in (x.split() for x in read("/proc/mounts").splitlines()) if f[1] == "/"]
        if not root or "ro" not in root[-1][3].split(","):
            problems.append("the root filesystem is writable")
        points = {f[1]: f for f in (x.split() for x in read("/proc/mounts").splitlines())}
        temporary = points.get("/tmp")
        if temporary is None or temporary[2] != "tmpfs":
            problems.append("/tmp is not the in-memory filesystem")
        elif not {"noexec", "nosuid", "nodev"} <= set(temporary[3].split(",")):
            problems.append("/tmp allows execution, set-id or devices")
        if "/dev/shm" in points:
            problems.append("shared memory is mounted")
    except (OSError, KeyError, ValueError, IndexError):
        problems.append("the process boundary could not be inspected")
    return problems


def verify_boundary(env: Mapping[str, str]) -> None:
    problems = boundary_problems(env)
    if problems:
        raise BoundaryError("; ".join(problems))
