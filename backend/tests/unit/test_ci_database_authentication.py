"""The refused sign-in checks. Fakes stand in for the server and driver."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from tests import isolation
from tests.ci_database import authentication, provision, selection
from tests.ci_database.profile import load_profile
from tests.ci_database.verify import CiVerificationError
from tests.unit.ci_database_support import (
    BOOTSTRAP_PASSWORD,
    MIGRATOR_PASSWORD,
    TESTER_PASSWORD,
    FakeAuthentication,
    FakeServer,
    ci_environment,
)

_SECRETS = (BOOTSTRAP_PASSWORD, MIGRATOR_PASSWORD, TESTER_PASSWORD)


def _url() -> Any:
    env = ci_environment("verify")
    return load_profile(env, purpose="verify", exists=lambda _: False).url()


@pytest.mark.parametrize(
    ("exchange", "outcome"),
    [
        ((True, False, True), authentication.CONNECTED),
        ((True, False, False), authentication.CONNECTED),
        ((False, True, False), authentication.PASSWORD_REQUIRED),
        ((False, False, True), authentication.PASSWORD_REJECTED),
        ((False, False, False), authentication.UNAVAILABLE),  # refused, timeout, DNS, ...
    ],
)
def test_outcomes_come_from_the_authentication_exchange(
    exchange: tuple[bool, bool, bool], outcome: str
) -> None:
    assert authentication.classify(authentication.Exchange(*exchange)) == outcome


def test_a_probe_names_every_parameter_and_supplies_no_other_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def connect(parameters: str) -> tuple[bool, bool, bool]:
        seen.append(parameters)
        return (False, True, False)

    monkeypatch.setenv("PGPASSWORD", "inherited-from-somewhere")
    found = authentication.probe(_url(), role="nexus_ci_bootstrap", password=None, connect=connect)
    assert found == authentication.PASSWORD_REQUIRED
    (text,) = seen
    for part in ("host=127.0.0.1", "port=55432", "user=nexus_ci_bootstrap", "passfile="):
        assert part in text
    assert "password=" not in text.replace("passfile=", "")
    assert isolation.take_violations() == []


def test_the_positive_control_demands_scram() -> None:
    seen: list[str] = []

    def connect(parameters: str) -> tuple[bool, bool, bool]:
        seen.append(parameters)
        return (True, False, True)

    authentication.probe(
        _url(),
        role="nexus_ci_tester",
        password=TESTER_PASSWORD,
        require_scram=True,
        connect=connect,
    )
    assert "require_auth=scram-sha-256" in seen[0]


def test_an_unexpected_driver_error_is_unavailable_and_carries_no_text() -> None:
    def explode(parameters: str) -> tuple[bool, bool, bool]:
        raise OSError(parameters)

    found = authentication.probe(
        _url(), role="nexus_ci_tester", password=TESTER_PASSWORD, connect=explode
    )
    assert found == authentication.UNAVAILABLE


@contextmanager
def _verified(server: FakeServer) -> Iterator[Any]:
    class Connection:
        execute = staticmethod(server.execute)

        @contextmanager
        def begin(self) -> Iterator[None]:
            yield

    class Engine:
        @contextmanager
        def connect(self) -> Iterator[Any]:
            yield Connection()

    yield Engine()


def _retired() -> tuple[FakeServer, FakeAuthentication]:
    env = ci_environment("verify")
    server = FakeServer(load_profile(env, purpose="verify", exists=lambda _: False))
    signing_in = FakeAuthentication()
    signing_in.passwords["nexus_ci_bootstrap"] = None
    signing_in.passwords["nexus_ci_migrator"] = None
    return server, signing_in


def _preflight(server: FakeServer, signing_in: FakeAuthentication) -> None:
    authentication.preflight(
        ci_environment("verify"), probing=signing_in, verified=lambda env: _verified(server)
    )


def test_the_expected_server_passes_the_preflight() -> None:
    server, signing_in = _retired()
    _preflight(server, signing_in)
    assert {role for role, _ in signing_in.attempts} == {
        "nexus_ci_bootstrap",
        "nexus_ci_migrator",
        "nexus_ci_tester",
    }
    assert server.writes() == []


@pytest.mark.parametrize(
    ("break_it", "reason"),
    [
        (lambda s, a: setattr(a, "method", "trust"), "control: expected connected"),
        (lambda s, a: setattr(a, "down", True), "observed unavailable"),
        (lambda s, a: a.passwords.update(nexus_ci_tester="other"), "control"),
        (lambda s, a: setattr(s, "login_roles", ["nexus_ci_tester"]), "three of this run"),
        (lambda s, a: setattr(s, "assumable", ["nexus_ci_migrator"]), "assume another role"),
    ],
)
def test_the_preflight_fails_closed(break_it: Any, reason: str) -> None:
    server, signing_in = _retired()
    _preflight(server, signing_in)  # the unchanged server passes
    break_it(server, signing_in)
    with pytest.raises(authentication.AuthenticationError, match=reason) as raised:
        _preflight(server, signing_in)
    assert not any(secret in str(raised.value) for secret in _SECRETS)


@pytest.mark.parametrize("role", authentication.PRIVILEGED_ROLES)
@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        (("connected", "password rejected"), "without password"),
        (("unavailable", "password rejected"), "without password"),
        (("password required", "connected"), "with password"),
        (("password required", "password required"), "with password"),
        (("password required", "unavailable"), "with password"),
    ],
)
def test_a_privileged_sign_in_that_is_not_clearly_refused_fails(
    role: str, answers: tuple[str, str], reason: str
) -> None:
    replies = iter(answers)
    with pytest.raises(authentication.AuthenticationError, match=reason):
        authentication.require_refused(lambda *a, **kw: next(replies), _url(), role)


@pytest.mark.parametrize(
    "rules",
    [
        [("local", "trust", "")],
        [("host", "trust", "")],
        [("host", "scram-sha-256", ""), ("host", "trust", "")],
        [("host", "md5", "")],
        [("host", "scram-sha-256", "bad line")],
        [],
    ],
)
def test_a_permissive_or_unreadable_host_configuration_is_refused(rules: list[Any]) -> None:
    profile = load_profile(ci_environment("provision"), purpose="provision", exists=lambda _: False)
    server = FakeServer(profile)
    provision.verify_host_authentication(server)
    server.hba = rules
    with pytest.raises(CiVerificationError):
        provision.verify_host_authentication(server)


@pytest.mark.parametrize("failing", ["boundary", "authentication"])
def test_no_test_is_collected_when_a_preflight_fails(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    called: list[str] = []

    def boundary(env: Any) -> None:
        called.append("boundary")
        if failing == "boundary":
            raise selection.boundary.BoundaryError("running as root")

    def auth(env: Any) -> None:
        called.append("authentication")
        raise authentication.AuthenticationError("bootstrap: expected password required")

    monkeypatch.setattr(selection.boundary, "verify_boundary", boundary)
    monkeypatch.setattr(selection.authentication, "preflight", auth)
    session: Any = type("S", (), {})()
    session.config = type("C", (), {"option": type("O", (), {"collectonly": False})()})()
    with pytest.raises(pytest.UsageError, match=failing if failing == "authentication" else "root"):
        selection.Suite().pytest_sessionstart(session)
    assert called[-1] == failing
