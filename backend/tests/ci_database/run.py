"""Command line for the guarded workflow:

    python -m tests.ci_database.run provision
    python -m tests.ci_database.run migrate released|0021|0022|0023
    python -m tests.ci_database.run verify
    python -m tests.ci_database.run retire

The profile is validated before anything else. Then `tests.isolation` is
installed, so the driver can reach only the target the profile built. No
subprocess is started and no URL, password or driver message is printed.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.repositories import embedding_schema_repository
from tests import isolation
from tests.ci_database import authentication, migrate, provision, verify
from tests.ci_database.profile import MIGRATOR_ROLE, CiProfile, CiProfileRefusal, load_profile
from tests.ci_database.verify import CiVerificationError
from tests.integration.embedding_db_guard import GuardRefusal

_OPTIONS = "-c statement_timeout=120000 -c lock_timeout=10000"


def _engine(factory: Callable[..., Any], url: URL, *, search_path: str = "", **kwargs: Any) -> Any:
    options = _OPTIONS + (f" -c search_path={search_path}" if search_path else "")
    return factory(
        url,
        poolclass=NullPool,
        connect_args={"options": options, "connect_timeout": 10, "prepare_threshold": None},
        **kwargs,
    )


def _provision(
    profile: CiProfile, factory: Callable[..., Any], probing: Callable[..., str]
) -> None:
    maintenance = profile.url(provision.MAINTENANCE_DATABASE)
    with isolation.permitted_database(maintenance):
        engine = _engine(factory, maintenance, isolation_level="AUTOCOMMIT")
        with engine.connect() as connection:
            provision.verify_untouched_server(connection, profile)
            provision.create_database(connection, profile)
    with isolation.permitted_database(profile.url()):
        engine = _engine(factory, profile.url(), isolation_level="AUTOCOMMIT")
        with engine.connect() as connection:
            provision.prepare_database(connection, profile, probing=probing)


def _retire(profile: CiProfile, factory: Callable[..., Any], probing: Callable[..., str]) -> None:
    """The migration role removes its own password, then shows that neither no
    password nor the old one signs in. The open session is the positive control."""
    with isolation.permitted_database(profile.url()):
        engine = _engine(factory, profile.url(), isolation_level="AUTOCOMMIT")
        with engine.connect() as connection:
            verify.verify_target(connection, profile)
            verify.verify_revision(connection, "0023")
            verify.run(connection, f"ALTER ROLE {MIGRATOR_ROLE} PASSWORD NULL")
            authentication.require_refused(
                probing, profile.url(), MIGRATOR_ROLE, password=profile.passwords[MIGRATOR_ROLE]
            )
            verify.verify_server(connection, profile, database=profile.database)


def _verify(profile: CiProfile, factory: Callable[..., Any]) -> list[str]:
    """As the restricted role: identity, limits, and the worker's schema preflight."""
    with isolation.permitted_database(profile.url()):
        engine = _engine(factory, profile.url(), search_path="nexus,public")
        with engine.connect() as connection, connection.begin():
            verify.run(connection, "SET TRANSACTION READ ONLY")
            verify.verify_target(connection, profile)
            version = verify.verify_server(connection, profile, database=profile.database)
            extensions = verify.verify_extensions(connection)
            verify.verify_revision(connection, "0023")
            verify.verify_tester_grants(connection, "0023")
            with Session(bind=connection) as session:
                problems = embedding_schema_repository.find_schema_problems(session)
            if problems:
                raise CiVerificationError(f"schema preflight reported {len(problems)} problem(s)")
    # Observed values only, printed after every check passed. No identifiers.
    return [
        f"server_version_num={version}",
        *(f"{name}={v}@{schema}" for name, (v, schema) in sorted(extensions.items())),
        "database_identity=verified",
        "final_revision=0023",
        "restricted_role=verified",
        "schema_preflight=passed",
    ]


def main(
    argv: Sequence[str] | None = None,
    *,
    engine_factory: Callable[..., Any] | None = None,
    env: dict[str, str] | None = None,
    probing: Callable[..., str] = authentication.probe,
) -> int:
    parser = argparse.ArgumentParser(prog="tests.ci_database.run")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("provision")
    commands.add_parser("migrate").add_argument("stage", choices=sorted(migrate.STAGES))
    commands.add_parser("verify")
    commands.add_parser("retire")
    args = parser.parse_args(argv)
    factory = engine_factory or create_engine

    try:
        profile = load_profile(env, purpose=args.command)
        isolation.install()
        evidence: list[str] = []
        if args.command == "provision":
            _provision(profile, factory, probing)
        elif args.command == "verify":
            evidence = _verify(profile, factory)
        elif args.command == "retire":
            _retire(profile, factory, probing)
        else:
            with isolation.permitted_database(profile.url()):
                migrate.run_stage(_engine(factory, profile.url()), profile, args.stage)
    except CiProfileRefusal as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except (CiVerificationError, GuardRefusal, authentication.AuthenticationError) as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - driver messages quote SQL and targets
        state = getattr(getattr(exc, "orig", None), "sqlstate", None)
        print(f"failed: {type(exc).__name__} (sqlstate {state})", file=sys.stderr)
        return 1
    for line in evidence:
        print(f"evidence: {line}")
    print(f"{args.command}: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
