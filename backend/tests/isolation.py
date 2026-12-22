"""Safe-by-default test isolation, installed by the root `conftest.py`.

For the whole test process:

- application database and provider credentials are removed from the
  environment, and the application's settings stop reading `.env`;
- outbound sockets and DNS lookups are refused unless a test holds an explicit
  provider authorization for that host;
- `psycopg` connections are refused unless a database guard has verified that
  exact target;
- every refusal is recorded, so a test fails even if code under test swallowed
  the error.

**Limits.** This is interception inside one Python process, not operating-system
network isolation. It does not cover subprocesses, other native drivers or
extension modules that open sockets themselves, UDP `sendto`, or code that
replaces these functions.
"""

from __future__ import annotations

import os
import socket
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import psycopg

from app.config import Settings, get_settings

APPLICATION_VARIABLES = (
    "DATABASE_URL",
    "DIRECT_DATABASE_URL",
    "SUPABASE_URL",
    "SUPABASE_ANON_KEY",
    "SUPABASE_SERVICE_KEY",
    "SUPABASE_STORAGE_BUCKET",
    "SEC_USER_AGENT",
    "FRED_API_KEY",
    "OPENFIGI_API_KEY",
    "COURTLISTENER_API_TOKEN",
    "FINRA_CLIENT_ID",
    "FINRA_CLIENT_SECRET",
    "PACER_USERNAME",
    "PACER_PASSWORD",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_ENDPOINT",
    "EMBEDDING_API_KEY",
)
# Kept, after removal, only so a database guard can *refuse* a test target that
# the application also uses.
_REFUSAL_ONLY = ("DATABASE_URL", "DIRECT_DATABASE_URL", "SUPABASE_URL")

LIVE_PROVIDERS_ENV = "NEXUS_ALLOW_LIVE_PROVIDER_TESTS"
PROVIDER_HOSTS: dict[str, tuple[str, ...]] = {
    "sec": ("www.sec.gov", "data.sec.gov", "efts.sec.gov"),
    "fred": ("api.stlouisfed.org",),
    "openfigi": ("api.openfigi.com",),
    "courtlistener": ("www.courtlistener.com",),
    "anthropic": ("api.anthropic.com",),
}


class LiveAccessBlocked(OSError):
    """A connection this test process was not authorized to open."""


class ProviderSkip(Exception):
    """This provider was not requested."""


class ProviderRefusal(Exception):
    """Live provider testing was requested with unsafe or incomplete settings."""


_captured: dict[str, str] = {}
_violations: list[str] = []
_permitted_hosts: list[str] = []
_permitted_addresses: set[str] = set()
_permitted_databases: list[tuple[str, str, str, str]] = []
_local = threading.local()
_installed = False


def capture_and_remove(environ: Any) -> dict[str, str]:
    """Removes application credentials from `environ` (case-insensitively) and
    returns the few values the database guards need for refusals."""
    kept: dict[str, str] = {}
    for name in [n for n in environ if n.upper() in APPLICATION_VARIABLES]:
        if name.upper() in _REFUSAL_ONLY:
            kept[name.upper()] = environ[name]
        del environ[name]
    return kept


def guard_environment() -> dict[str, str]:
    """The environment for a database guard, including the removed application
    targets so that they can be refused."""
    return {**_captured, **os.environ}


def take_violations() -> list[str]:
    found = list(_violations)
    _violations.clear()
    return found


def _block(kind: str, detail: str) -> None:
    _violations.append(f"{kind} {detail}")
    raise LiveAccessBlocked(f"test isolation: unauthorized {kind} to {detail} was blocked")


# --- network ---------------------------------------------------------------------------------


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")


def _install_network_guard() -> None:
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo
    original_socketpair = socket.socketpair

    def check(address: Any) -> None:
        if not isinstance(address, tuple):
            return
        host = str(address[0])
        if getattr(_local, "in_socketpair", False) and _is_loopback(host):
            return
        if host in _permitted_addresses:
            return
        _block("network connection", f"{host}:{address[1]}")

    def connect(self: socket.socket, address: Any) -> None:
        check(address)
        original_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        check(address)
        return original_connect_ex(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        name = host.decode() if isinstance(host, bytes) else host
        if name is None or getattr(_local, "in_socketpair", False):
            return original_getaddrinfo(host, *args, **kwargs)
        if name.lower() not in _permitted_hosts:
            _block("name lookup", str(name))
        found = original_getaddrinfo(host, *args, **kwargs)
        _permitted_addresses.update(str(entry[4][0]) for entry in found)
        return found

    def socketpair(*args: Any, **kwargs: Any) -> Any:
        # Windows builds a socket pair over loopback; this is the only loopback
        # TCP connection a test may open (asyncio needs it).
        _local.in_socketpair = True
        try:
            return original_socketpair(*args, **kwargs)
        finally:
            _local.in_socketpair = False

    socket.socket.connect = connect  # type: ignore[method-assign,assignment]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign,assignment]
    socket.getaddrinfo = getaddrinfo
    socket.socketpair = socketpair


@contextmanager
def permitted_hosts(hosts: tuple[str, ...]) -> Iterator[None]:
    added = [h.lower() for h in hosts]
    _permitted_hosts.extend(added)
    try:
        yield
    finally:
        for host in added:
            _permitted_hosts.remove(host)
        if not _permitted_hosts:
            _permitted_addresses.clear()


# --- database driver -------------------------------------------------------------------------


def database_target(kwargs: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(kwargs.get("host", "")).lower().rstrip("."),
        str(kwargs.get("port", "")),
        str(kwargs.get("dbname", "")),
        str(kwargs.get("user", "")),
    )


def check_database_connection(conninfo: str, kwargs: Mapping[str, Any]) -> None:
    target = database_target(kwargs)
    redirected = conninfo or kwargs.get("hostaddr") or kwargs.get("service")
    if redirected or target not in _permitted_databases:
        _block("database connection", f"{target[0] or '<default host>'}:{target[1] or '?'}")


def _install_driver_guard() -> None:
    original = psycopg.Connection.connect.__func__  # type: ignore[attr-defined]

    def connect(cls: Any, conninfo: str = "", **kwargs: Any) -> Any:
        check_database_connection(conninfo, kwargs)
        return original(cls, conninfo, **kwargs)

    async def connect_async(cls: Any, conninfo: str = "", **kwargs: Any) -> Any:
        _block("database connection", "asynchronous driver")

    psycopg.Connection.connect = classmethod(connect)  # type: ignore[assignment]
    psycopg.connect = psycopg.Connection.connect
    psycopg.AsyncConnection.connect = classmethod(connect_async)  # type: ignore[assignment]


@contextmanager
def permitted_database(url: Any) -> Iterator[None]:
    """Allows the driver to reach exactly this verified URL, while held."""
    target = database_target(
        {"host": url.host, "port": url.port, "dbname": url.database, "user": url.username}
    )
    _permitted_databases.append(target)
    try:
        yield
    finally:
        _permitted_databases.remove(target)


# --- live providers --------------------------------------------------------------------------


def authorized_providers(env: Mapping[str, str]) -> frozenset[str]:
    """Providers named one by one. There is deliberately no "all"."""
    raw = env.get(LIVE_PROVIDERS_ENV, "")
    if raw in ("", "0"):
        return frozenset()
    names = frozenset(part.strip() for part in raw.split(","))
    if not names <= PROVIDER_HOSTS.keys():
        raise ProviderRefusal(
            f"{LIVE_PROVIDERS_ENV} must be a comma-separated list from {sorted(PROVIDER_HOSTS)}"
        )
    return names


@contextmanager
def provider_access(
    provider: str, env: Mapping[str, str], *required: str
) -> Iterator[dict[str, str]]:
    """Authorizes one provider's hosts and returns its dedicated test settings.
    Application credentials are never used."""
    if provider not in authorized_providers(env):
        raise ProviderSkip(f"live provider '{provider}' not named in {LIVE_PROVIDERS_ENV}")
    missing = [name for name in required if not env.get(name, "").strip()]
    if missing:
        raise ProviderRefusal(f"live provider '{provider}' needs {', '.join(missing)}")
    with permitted_hosts(PROVIDER_HOSTS[provider]):
        yield {name: env[name] for name in required}


def install() -> None:
    """Idempotent. Call before any application module reads its settings."""
    global _installed
    if _installed:
        return
    _installed = True
    _captured.update(capture_and_remove(os.environ))
    Settings.model_config["env_file"] = None
    get_settings.cache_clear()
    _install_network_guard()
    _install_driver_guard()
