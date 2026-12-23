"""Shows that the server refuses the privileged roles without their passwords.

A failed connection proves nothing by itself: the server may be down, the port
wrong or the database missing. So each probe is classified from what libpq
reports about the authentication exchange, never from message text, and every
refusal is paired with a successful sign-in to the same target.

- `PASSWORD_REQUIRED`: the server asked for a password and none was given.
- `PASSWORD_REJECTED`: a password was sent and no session resulted. Under
  `trust` a wrong password connects, so this cannot be passed by accident.
- anything else is `UNAVAILABLE` and fails the check.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from psycopg import conninfo, pq
from sqlalchemy.engine import URL

from tests import isolation
from tests.ci_database import sessions, verify
from tests.ci_database.profile import (
    BOOTSTRAP_ROLE,
    MIGRATOR_ROLE,
    TESTER_ROLE,
    CiProfile,
)

CONNECTED = "connected"
PASSWORD_REQUIRED = "password required"
PASSWORD_REJECTED = "password rejected"
UNAVAILABLE = "unavailable"
PRIVILEGED_ROLES = (BOOTSTRAP_ROLE, MIGRATOR_ROLE)

LOGIN_ROLES_SQL = "SELECT rolname FROM pg_roles WHERE rolcanlogin AND rolname !~ '^pg_'"
ASSUMABLE_ROLES_SQL = (
    "SELECT rolname FROM pg_roles WHERE rolname <> current_user "
    "AND pg_has_role(current_user, oid, 'MEMBER')"
)


class Exchange(NamedTuple):
    connected: bool
    needs_password: bool
    used_password: bool


class AuthenticationError(Exception):
    """A safeguard is missing or could not be shown. Never carries a value."""


def _libpq(parameters: str) -> Exchange:
    connection = pq.PGconn.connect(parameters.encode())
    try:
        return Exchange(
            connection.status == pq.ConnStatus.OK,
            connection.needs_password,
            connection.used_password,
        )
    finally:
        connection.finish()


def classify(exchange: Exchange) -> str:
    if exchange.connected:
        return CONNECTED
    if exchange.needs_password:
        return PASSWORD_REQUIRED
    return PASSWORD_REJECTED if exchange.used_password else UNAVAILABLE


def probe(
    url: URL,
    *,
    role: str,
    password: str | None,
    require_scram: bool = False,
    connect: Callable[[str], Any] = _libpq,
) -> str:
    """One sign-in attempt at the profile's target as `role`. Every parameter is
    explicit, and the password file is empty, so nothing else can supply one."""
    parameters: dict[str, Any] = {
        "host": url.host,
        "port": url.port,
        "dbname": url.database,
        "user": role,
        "sslmode": "disable",
        "gssencmode": "disable",
        "passfile": os.devnull,
        "connect_timeout": 10,
    }
    if password is not None:
        parameters["password"] = password
    if require_scram:
        parameters["require_auth"] = "scram-sha-256"
    target = url.set(username=role)
    with isolation.permitted_database(target):
        isolation.check_database_connection("", parameters)
        try:
            exchange = connect(conninfo.make_conninfo(**parameters))
        except Exception:  # noqa: BLE001 - driver text can name the target
            return UNAVAILABLE
    return classify(Exchange(*exchange))


def _expect(found: str, wanted: str, what: str) -> None:
    if found != wanted:
        raise AuthenticationError(f"{what}: expected {wanted}, observed {found}")


def require_refused(
    probing: Callable[..., str], url: URL, role: str, *, password: str | None = None
) -> None:
    """Without a password, and with `password` (a wrong or retired one)."""
    _expect(probing(url, role=role, password=None), PASSWORD_REQUIRED, f"{role} without password")
    wrong = password if password is not None else secrets.token_hex(32)
    _expect(probing(url, role=role, password=wrong), PASSWORD_REJECTED, f"{role} with password")


def require_signed_in(probing: Callable[..., str], url: URL, role: str, password: str) -> None:
    """The positive control: the same target is reachable and demands SCRAM."""
    found = probing(url, role=role, password=password, require_scram=True)
    _expect(found, CONNECTED, f"{role} control")


def verify_roles(connection: Any) -> None:
    """As the test role: the three roles exist, and it can assume no other."""
    logins = {r[0] for r in verify.run(connection, LOGIN_ROLES_SQL)}
    if logins != {BOOTSTRAP_ROLE, MIGRATOR_ROLE, TESTER_ROLE}:
        raise AuthenticationError("the login roles are not the three of this run")
    if list(verify.run(connection, ASSUMABLE_ROLES_SQL)):
        raise AuthenticationError("the test role can assume another role")


def preflight(
    env: Mapping[str, str],
    *,
    probing: Callable[..., str] = probe,
    verified: Callable[..., Any] = sessions.verified_engine,
) -> None:
    """Run by the test process, on the path the tests will use, before any test:
    identity first, then the role limits, then the refused sign-ins."""
    profile: CiProfile = sessions.suite_profile(env)
    with verified(env) as engine:
        with engine.connect() as connection, connection.begin():
            verify_roles(connection)
    url = profile.url()
    require_signed_in(probing, url, TESTER_ROLE, profile.passwords[TESTER_ROLE])
    _expect(
        probing(url, role=TESTER_ROLE, password=None),
        PASSWORD_REQUIRED,
        "test role without password",
    )
    for role in PRIVILEGED_ROLES:
        require_refused(probing, url, role)
