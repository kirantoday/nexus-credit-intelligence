"""The runner's container verification, on simulated `docker inspect` output."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from tests.ci_database import container_check as check

_PINNED = "pgvector/pgvector:0.8.7-pg17@sha256:" + "b" * 64
_DB_ID = "d" * 64
_ROUTE = "Iface\tDestination\tGateway\n"
_ROUTE6 = "00000000000000000000000000000001 80 0 0 0 0 0 0 0 lo\n"
_SECRET = "tester" + "2" * 32


def _image() -> dict[str, Any]:
    return {"Id": "sha256:" + "a" * 64, "Config": {"Env": ["PATH=/usr/bin", "HOME=/tmp"]}}


def _container() -> dict[str, Any]:
    passed = [f"{n}={_SECRET}" for n in sorted(check.PASSED_VARIABLES)]
    return {
        "Name": "/nexus-ci-tests",
        "Image": "sha256:" + "a" * 64,
        "State": {"Status": "created"},
        "Mounts": [],
        "Config": {
            "User": "65534:65534",
            "Entrypoint": ["python", "-m", "tests.ci_database.suite"],
            "Cmd": None,
            "Env": ["PATH=/usr/bin", "HOME=/tmp", *passed],
        },
        "HostConfig": {
            "Privileged": False,
            "CapAdd": None,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "ReadonlyRootfs": True,
            "Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=256m"},
            "IpcMode": "none",
            "CgroupnsMode": "private",
            "PidsLimit": 512,
            "Memory": 4 * 1024**3,
            "NetworkMode": f"container:{_DB_ID}",
            "Binds": None,
            "Devices": [],
            "PortBindings": {},
            "PidMode": "",
        },
    }


def _database() -> dict[str, Any]:
    return {
        "Id": _DB_ID,
        "Name": "/nexus-ci-db",
        "State": {"Status": "running"},
        "Config": {"Image": _PINNED},
        "Mounts": [],
        "HostConfig": {"Tmpfs": {"/var/lib/postgresql/data": "rw"}},
        "NetworkSettings": {"Networks": {}, "Ports": {"5432/tcp": None}},
    }


def _write(directory: Path, **changes: Any) -> Path:
    files = {
        "image.json": json.dumps([_image()]),
        "container.json": json.dumps([_container()]),
        "database.json": json.dumps([_database()]),
        "route": _ROUTE,
        "ipv6_route": _ROUTE6,
    }
    for name, value in changes.items():
        name = name.replace("_json", ".json")
        if value is None:
            del files[name]
        else:
            files[name] = value if isinstance(value, str) else json.dumps(value)
    for name, value in files.items():
        (directory / name).write_text(value, encoding="utf-8")
    return directory


def _problems(directory: Path) -> list[str]:
    return check.check(directory, pinned_image=_PINNED)


def _changed(base: dict[str, Any], path: str, value: Any) -> list[dict[str, Any]]:
    changed = copy.deepcopy(base)
    *parents, key = path.split(".")
    target = changed
    for parent in parents:
        target = target[parent]
    target[key] = value
    return [changed]


def test_the_reviewed_containers_pass(tmp_path: Path) -> None:
    assert _problems(_write(tmp_path)) == []


@pytest.mark.parametrize(
    ("path", "value", "reason"),
    [
        ("Image", "sha256:" + "c" * 64, "not the image built"),
        ("Name", "/other", "test container name"),
        ("State.Status", "running", "already started"),
        ("Config.User", "0:0", "unprivileged user"),
        ("Config.User", "", "unprivileged user"),
        ("Config.Entrypoint", ["sh"], "entry point"),
        ("Config.Cmd", ["-c", "id"], "command arguments"),
        ("HostConfig.Privileged", True, "Privileged"),
        ("HostConfig.CapAdd", ["SYS_ADMIN"], "CapAdd"),
        ("HostConfig.CapDrop", [], "capabilities"),
        ("HostConfig.SecurityOpt", [], "escalation"),
        ("HostConfig.SecurityOpt", ["no-new-privileges", "seccomp=unconfined"], "confinement"),
        ("HostConfig.ReadonlyRootfs", False, "writable"),
        ("HostConfig.Binds", ["/var/run/docker.sock:/var/run/docker.sock"], "Binds"),
        ("Mounts", [{"Type": "bind", "Source": "/home/runner"}], "mount is attached"),
        ("HostConfig.Devices", [{"PathOnHost": "/dev/sda"}], "Devices"),
        ("HostConfig.PidMode", "host", "PidMode"),
        ("HostConfig.IpcMode", "host", "IPC"),
        ("HostConfig.CgroupnsMode", "host", "cgroup"),
        ("HostConfig.PidsLimit", 0, "process limit"),
        ("HostConfig.Memory", 0, "memory limit"),
        ("HostConfig.Tmpfs", {}, "temporary storage"),
        ("HostConfig.Tmpfs", {"/tmp": "rw,size=256m"}, "temporary storage"),
        ("HostConfig.NetworkMode", "bridge", "network namespace"),
        ("HostConfig.NetworkMode", "container:" + "e" * 64, "network namespace"),
        ("HostConfig.PortBindings", {"80/tcp": [{}]}, "PortBindings"),
    ],
)
def test_each_weakening_of_the_test_container_is_refused(
    tmp_path: Path, path: str, value: Any, reason: str
) -> None:
    found = _problems(_write(tmp_path, container_json=_changed(_container(), path, value)))
    assert len(found) == 1 and reason in found[0], found


@pytest.mark.parametrize(
    "name", ["GITHUB_TOKEN", "NEXUS_CI_BOOTSTRAP_PASSWORD", "OPENAI_API_KEY", "DATABASE_URL"]
)
def test_an_extra_variable_is_refused_by_name_only(tmp_path: Path, name: str) -> None:
    container = _container()
    container["Config"]["Env"].append(f"{name}={_SECRET}")
    found = _problems(_write(tmp_path, container_json=[container]))
    assert found == [f"unexpected variable {name}"]


@pytest.mark.parametrize(
    ("path", "value", "reason"),
    [
        ("Config.Image", "postgres:latest", "pinned image"),
        ("State.Status", "exited", "not running"),
        ("Mounts", [{"Type": "bind"}], "host access"),
        ("HostConfig.Tmpfs", {}, "not held in memory"),
        ("NetworkSettings.Networks", {"bridge": {}}, "attached to a network"),
        ("NetworkSettings.Ports", {"55432/tcp": [{"HostPort": "55432"}]}, "still published"),
    ],
)
def test_each_weakening_of_the_database_container_is_refused(
    tmp_path: Path, path: str, value: Any, reason: str
) -> None:
    found = _problems(_write(tmp_path, database_json=_changed(_database(), path, value)))
    assert len(found) == 1 and reason in found[0], found


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"route": _ROUTE + "eth0\t00000000\t010011AC\n"}, "IPv4 route"),
        ({"route": ""}, "IPv4 route"),
        ({"ipv6_route": "00 00 eth0\n"}, "IPv6 route"),
        ({"container_json": "not json"}, "could not be read"),
        ({"container_json": []}, "could not be read"),
        ({"container_json": [{}]}, "could not be read"),
        ({"database_json": None}, "could not be read"),
        ({"image_json": None}, "could not be read"),
    ],
)
def test_missing_or_malformed_evidence_is_never_a_pass(
    tmp_path: Path, changes: dict[str, Any], reason: str
) -> None:
    found = _problems(_write(tmp_path, **changes))
    assert found and reason in found[0]


def test_output_never_contains_a_value(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    container = _container()
    container["Config"]["User"] = "0"
    _write(tmp_path, container_json=[container])
    assert check.main([str(tmp_path)], {"NEXUS_PG_IMAGE": _PINNED}) == 1
    output = capsys.readouterr()
    assert _SECRET not in output.out + output.err and "evidence:" not in output.out
    _write(tmp_path)
    assert check.main([str(tmp_path)], {"NEXUS_PG_IMAGE": _PINNED}) == 0
    assert "container_verification=passed" in capsys.readouterr().out
    assert check.main([str(tmp_path)], {}) == 2
