"""The ephemeral CI profile: what it accepts, what it refuses, and that the
existing database contracts are unchanged. Offline."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.ci_database.profile import (
    CiProfile,
    CiProfileRefusal,
    load_profile,
)
from tests.integration import embedding_db_guard as guard
from tests.unit.ci_database_support import (
    BOOTSTRAP_PASSWORD,
    DATABASE,
    MARKER,
    MIGRATOR_PASSWORD,
    NONCE,
    TESTER_PASSWORD,
    ci_environment,
)

_SECRETS = (BOOTSTRAP_PASSWORD, MIGRATOR_PASSWORD, TESTER_PASSWORD, MARKER, NONCE)


def _load(env: dict[str, str], purpose: str = "migrate") -> CiProfile:
    return load_profile(env, purpose=purpose, exists=lambda _: False)


def _refused(env: dict[str, str], purpose: str = "migrate") -> str:
    with pytest.raises(CiProfileRefusal) as raised:
        _load(env, purpose)
    message = str(raised.value)
    assert not any(secret in message for secret in _SECRETS)
    return message


@pytest.mark.parametrize(
    ("purpose", "role"),
    [
        ("provision", "nexus_ci_bootstrap"),
        ("migrate", "nexus_ci_migrator"),
        ("verify", "nexus_ci_tester"),
    ],
)
def test_a_complete_ci_environment_is_accepted(purpose: str, role: str) -> None:
    profile = _load(ci_environment(purpose), purpose)
    url = profile.url()
    assert (url.drivername, url.host, url.port) == ("postgresql+psycopg", "127.0.0.1", 55432)
    assert (url.username, url.database) == (role, DATABASE)
    assert dict(url.query) == {"sslmode": "disable"}
    assert not any(secret in repr(profile) for secret in _SECRETS)
    assert not any(secret in str(url) for secret in _SECRETS[:3])


@pytest.mark.parametrize(
    "name",
    [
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
        "NEXUS_CI_MIGRATOR_PASSWORD",
    ],
)
def test_every_required_value_is_required(name: str) -> None:
    assert name in _refused(ci_environment(**{name: None}))


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("NEXUS_ALLOW_EPHEMERAL_CI_DB", "true"),
        ("RUNNER_ENVIRONMENT", "self-hosted"),
        ("RUNNER_OS", "Windows"),
        ("GITHUB_REPOSITORY", "someone/fork"),
        ("GITHUB_EVENT_NAME", "pull_request"),
        ("GITHUB_EVENT_NAME", "pull_request_target"),
        ("GITHUB_EVENT_NAME", "schedule"),
        ("GITHUB_REF", "refs/heads/main"),
        ("GITHUB_REF", "refs/heads/ci-database/"),
        ("GITHUB_REF", "refs/heads/ci-database/first-run"),
        ("GITHUB_REF", "refs/heads/ci-database/" + "c3" * 20 + "/again"),
        ("GITHUB_WORKFLOW_REF", "kirantoday/nexus-credit-intelligence/.github/workflows/ci.yml@x"),
        ("GITHUB_RUN_ID", "0"),
        ("GITHUB_RUN_ID", "999999"),  # does not match the database name
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("NEXUS_CI_DB_NAME", "postgres"),
        ("NEXUS_CI_DB_NAME", "nexus_ci_123456_2"),
        ("NEXUS_CI_DB_CONFIRM", "disposable:127.0.0.1/postgres"),
        ("NEXUS_CI_DB_MARKER", "nexus-disposable:short"),
        ("NEXUS_CI_DB_MARKER", "nexus-disposable:" + "b2" * 16),  # equals the nonce
        ("NEXUS_CI_SERVER_NONCE", "production"),
        ("NEXUS_CI_MIGRATOR_PASSWORD", "password"),
        ("NEXUS_CI_MIGRATOR_PASSWORD", "x" * 31 + "'"),
    ],
)
def test_wrong_values_are_refused(name: str, value: str) -> None:
    # Two values are individually well formed and fail a cross-check instead.
    reason = {"999999": "NEXUS_CI_DB_NAME", "nexus-disposable:" + "b2" * 16: "independent"}
    assert reason.get(value, name) in _refused(ci_environment(**{name: value}))


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "::1",
        "[::1]",
        "0.0.0.0",
        "127.0.0.2",
        "127.1",
        "10.0.0.5",
        "db.example.com",
        "db.abcdefgh.supabase.co",
        "aws-0-us-east-1.pooler.supabase.com",
        "production.internal",
        "/var/run/postgresql",
        "127.0.0.1,db.example.com",
        "127.0.0.1?host=db.example.com",
        "%31%32%37.0.0.1",
        "127.0.0.1 ",
    ],
)
def test_only_the_literal_loopback_address_is_a_target(host: str) -> None:
    assert "NEXUS_CI_DB_HOST" in _refused(ci_environment(NEXUS_CI_DB_HOST=host))


@pytest.mark.parametrize("port", ["5432", "6543", "55433", "55432,5432", ""])
def test_only_the_dedicated_port_is_a_target(port: str) -> None:
    assert "NEXUS_CI_DB_PORT" in _refused(ci_environment(NEXUS_CI_DB_PORT=port))


@pytest.mark.parametrize(
    "name",
    [
        "DATABASE_URL",
        "database_url",
        "DIRECT_DATABASE_URL",
        "SUPABASE_URL",
        "SUPABASE_SERVICE_KEY",
        "NEXUS_CI_DB_URL",
        "NEXUS_TEST_DATABASE_URL",
        "NEXUS_EMBEDDING_TEST_DATABASE_URL",
        "PGHOST",
        "PGHOSTADDR",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGOPTIONS",
        "PGPASSFILE",
        "NEXUS_ALLOW_DB_TESTS",
        "NEXUS_ALLOW_LIVE_PROVIDER_TESTS",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "EMBEDDING_API_KEY",
        "EMBEDDINGS_ENABLED",
    ],
)
def test_application_configuration_redirects_and_providers_are_refused(name: str) -> None:
    value = "postgresql+psycopg://user:s3cr3t@db.example.com:5432/postgres?host=other"
    message = _refused(ci_environment(**{name: value}))
    assert name in message and "s3cr3t" not in message


@pytest.mark.parametrize(
    ("purpose", "extra"),
    [
        ("verify", "NEXUS_CI_BOOTSTRAP_PASSWORD"),
        ("verify", "NEXUS_CI_MIGRATOR_PASSWORD"),
        ("migrate", "NEXUS_CI_BOOTSTRAP_PASSWORD"),
        ("migrate", "NEXUS_CI_TESTER_PASSWORD"),
    ],
)
def test_a_step_cannot_hold_another_roles_credentials(purpose: str, extra: str) -> None:
    assert extra in _refused(ci_environment(purpose, **{extra: BOOTSTRAP_PASSWORD}), purpose)


def test_the_three_roles_need_different_passwords() -> None:
    env = ci_environment("provision", NEXUS_CI_TESTER_PASSWORD=BOOTSTRAP_PASSWORD)
    _refused(env, "provision")


def test_a_dotenv_file_in_the_checkout_is_refused() -> None:
    def only_backend(path: Path) -> bool:
        return path.name == ".env" and path.parent.name == "backend"

    with pytest.raises(CiProfileRefusal, match=".env"):
        load_profile(ci_environment(), purpose="migrate", exists=only_backend)


def test_an_unknown_purpose_is_refused() -> None:
    _refused(ci_environment(), "reset")


def test_the_existing_contract_still_refuses_loopback_and_missing_tls() -> None:
    """The CI profile is a separate path; it relaxed nothing in the guard."""
    base = {
        guard.OPT_IN_ENV: "1",
        guard.HOST_ENV: "127.0.0.1",
        guard.DATABASE_ENV: "postgres",
        guard.CONFIRM_ENV: "disposable:127.0.0.1/postgres",
        guard.MARKER_ENV: MARKER,
        guard.URL_ENV: "postgresql+psycopg://u:p@127.0.0.1:55432/postgres?sslmode=require",
    }
    with pytest.raises(guard.GuardRefusal, match="loopback"):
        guard.load_config({**ci_environment(), **base})
    remote = {
        **base,
        guard.HOST_ENV: "db.example.com",
        guard.CONFIRM_ENV: "disposable:db.example.com/postgres",
        guard.URL_ENV: "postgresql+psycopg://u:p@db.example.com:5432/postgres?sslmode=disable",
    }
    with pytest.raises(guard.GuardRefusal, match="sslmode"):
        guard.load_config(remote)


def test_the_ci_opt_in_grants_the_existing_contracts_nothing() -> None:
    with pytest.raises(guard.GuardSkip):
        guard.load_config(ci_environment())
