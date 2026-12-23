# Backend tests

## Default: offline

```
cd backend
python -m pytest
```

No database is contacted and no provider is called, **even when your shell or
`backend/.env` holds real credentials**. Offline and mocked tests run; tests that
need a database or a live provider are skipped. A skipped test has not passed.

For the whole test process (`tests/isolation.py`):

- application database and provider variables are removed, and `.env` is not read;
- network connections and name lookups are refused;
- the PostgreSQL driver is refused unless a guard verified that exact target;
- a refused attempt fails the test, even if the code under test caught the error.

**Limits.** This is interception inside one Python process, not operating-system
isolation. Subprocesses, other native drivers, extensions that open their own
sockets and UDP `sendto` are not covered. Stub subprocesses in tests.

## Database tests

Live database testing needs an **owner-approved disposable database** and the
ADR-013 exception. Setting these variables is not approval. See
`docs/proposed/10D-database-approval-plan.md`.

Set them in the shell only. Synthetic example:

```
NEXUS_ALLOW_DB_TESTS=1
NEXUS_TEST_DATABASE_URL=postgresql+psycopg://test_role:EXAMPLE@db.example-ref.supabase.co:5432/postgres?sslmode=require
NEXUS_TEST_EXPECTED_HOST=db.example-ref.supabase.co
NEXUS_TEST_EXPECTED_DATABASE=postgres
NEXUS_TEST_CONFIRM_DISPOSABLE=disposable:db.example-ref.supabase.co/postgres
NEXUS_TEST_DATABASE_MARKER=nexus-disposable:EXAMPLE_EXAMPLE_0001
```

The embedding database tests have their **own** set
(`NEXUS_ALLOW_EMBEDDING_DB_TESTS`, `NEXUS_EMBEDDING_TEST_*`) and require
revision `0023`. Neither set authorizes the other.

| Situation | Result |
|---|---|
| Opt-in unset | skip |
| Opt-in set, anything missing, ambiguous, mismatched or unverifiable | **fail** |
| Verified | one session on that connection, always rolled back |

Before any test write the guard checks, read-only: database name, the database
comment marker, the recorded revision and the required tables.

**The disposable database.** Name an owner and a deletion date. Its provisioner
stores the marker (`COMMENT ON DATABASE`); the test role must **not** be able to
set or change it, or create databases, and gets rights on the `nexus` schema only.
Whether Supabase permits that split is unverified.

**Rollback is not isolation.** A rolled-back test still takes locks, consumes
sequences and connections, and anything committed outside the test session (a
second connection, an autonomous statement) stays. That is why the target must be
disposable. Commit containment through savepoints is unit-tested with fakes only.

**TLS.** `sslmode=require` encrypts but does not verify the server's name.
`verify-full` with a trusted root certificate should be required later.

## Disposable CI database (ADR-022)

`tests/ci_database/` bootstraps one PostgreSQL inside a GitHub Actions job. It is
a separate profile: the contracts above are unchanged and still refuse loopback.
The bootstrap has run once (Phase 2B.2b, run 51235678907: released history and
drafts to 0023, then disposal). No test has ever run against that database.

```
python -m tests.ci_database.run provision
python -m tests.ci_database.run migrate released|0021|0022|0023
python -m tests.ci_database.run verify
```

**Configuration** is set only by the workflow template
(`docs/proposed/10D-ci-database-workflow.yml.template`): GitHub-hosted Linux, this
repository, the push that creates `ci-database/<reviewed commit>`, first attempt
only, `127.0.0.1:55432`, database `nexus_ci_<run>_1`, a matching confirmation string, two independent
per-run markers and one password per role. No URL is accepted. Any application,
URL, libpq, provider or other test-contract variable, or a `.env` file, refuses
the run.

**One run per approval.** The workflow skips later pushes and re-runs, and fails
unless the pushed commit has exactly one parent, the reviewed commit named by the
branch, and only adds the workflow (byte for byte the reviewed source, mode 644)
and, optionally, updates its guard test. Anyone who can push can edit these
checks; they stop accidents. A GitHub environment with required reviewers would be
a stronger control and needs a maintainer to change repository settings.

**Trust.** The job creates the container and passes a nonce as `cluster_name`,
which only takes effect at server start. Provisioning needs an untouched server
with that nonce, creates the database, then writes the marker. It cannot adopt an
existing database.

**Roles.** `nexus_ci_bootstrap` provisions and then loses its password;
`nexus_ci_migrator` owns the schema; `nexus_ci_tester` has row access only.

**Image.** `pgvector/pgvector:0.8.7-pg17`, pinned by digest: PostgreSQL 17.12 and
pgvector 0.8.7 according to Docker Hub registry metadata. Never pulled here; the
tooling checks server and extension versions at run time.

**Image review.** The image is pinned by digest. Review it, including upstream
release notes, before each authorized run. The container holds synthetic data,
listens on loopback and serves only the job.

**Credentials and cleanup.** Passwords are generated per run, masked, and passed
per step. The bootstrap password stays visible in `docker inspect` until disposal
but stops working after provisioning; a step with Docker access could still enter
the container. Disposal is a best-effort `always()` step; a cancelled or lost job
relies on the hosted runner being discarded.

**Evidence.** The run page shows a summary table, and the same facts as two
annotations that are readable without downloading job logs. Stages that did not
run read `skipped`. Versions and revision appear only if final verification passed.
Counts printed by the test run appear separately as "reported by tests,
unverified": test output can fail a run but never make one pass. A test run is accepted only
if the attached command succeeded, Docker records that same container as exited
with code 0 (not running, not out of memory, no error), and the final report shows
every test in the manifest passed.

**Limits.** Environment checks can be forged on purpose. The image is not Supabase
(no pooler, different roles).

**Not implemented yet:** downgrade or failure checks. Planned, in the disposable database only: a failed
revision leaves the recorded version unchanged; the 0023 downgrade refuses while
a job is `held`; 0023 to 0020 and back succeeds. Disposal, not downgrade, is the
cleanup.

**Removal.** Delete the workflow (if activated), this directory, its
`test_ci_database_*` tests and support module, and the template.

## Database suite on the CI database (Phase 2B.3a)

Workflow source: `docs/proposed/10D-ci-database-tests-workflow.yml.template`
(inactive). Its second container is permitted by ADR-023; running it is not.

**Selection.** A test is eligible only if it asks for a database session and no
live provider; the set must equal `tests/ci_database/manifest.txt` (347: 326
general, 14 embedding, 7 route). The 14 live-provider tests are excluded. Ordinary
CI fails if the manifest and the collection differ. To regenerate, then review:

```
python -m pytest -p tests.ci_database.selection --write-ci-manifest --collect-only -q
```

**A pass** means every selected test passed: a skip, expected failure, error,
zero selection or a row left in the database fails the run.

**Sessions.** With `NEXUS_ALLOW_EPHEMERAL_CI_DB` set, `db_session` and
`embedding_db_session` use `ci_database/sessions.py`: the CI profile, then
read-only checks of server, marker, role limits, versions, revision 0023 and
grants, on every connection. A refusal fails; it never falls back.

**Isolation.** The test container has no Docker socket, no capabilities and only
loopback; its one mount is an in-memory `/tmp` (PDF extraction needs it). It holds
the test role's password and run identifiers. The runner creates it, verifies the
effective configuration of both containers (`ci_database/container_check.py`) and
only then starts it; the suite also checks itself (`boundary.py`).

**Sign-in refusals.** Provisioning requires every network rule to demand SCRAM.
After each privileged password is removed, signing in with the old one must fail.
Before any test, from the test container, the test role must sign in using SCRAM
and both privileged roles must be refused with no password and with a wrong one
(`ci_database/authentication.py`). Outcomes come from libpq's authentication
state, not message text; anything unclear fails.

**Data.** Synthetic and created by the tests. Tests roll back, and a test that
ends its outer transaction fails. The six concurrency tests commit and run last;
each must start from an empty database and restore it, or it and the later ones
fail (`ci_database/cleanup.py`). This is for one disposable, serial run only, never
a shared or populated database. One fresh database per run.

**No pre-existing data.** A database test creates what it asserts on; it may not
rely on an earlier sync, script or test. The first supervised run (Phase 2B.3b)
passed 344 of 347: the other three read SOFR and high-yield data that a one-time
live FRED sync had left in a shared database. They now create synthetic
observations (`integration/synthetic_fred.py`) inside the rolled-back
transaction, so they test the database query, not live-synced FRED data. That
correction has been checked offline only; it needs a separately authorized run.

## Live provider tests

Name each provider. There is no "all".

```
NEXUS_ALLOW_LIVE_PROVIDER_TESTS=sec,fred
```

| Name | Dedicated settings (application keys are never used) |
|---|---|
| `sec` | `NEXUS_TEST_HTTP_USER_AGENT` |
| `fred` | `NEXUS_TEST_HTTP_USER_AGENT`, `NEXUS_TEST_FRED_API_KEY` |
| `openfigi` | `NEXUS_TEST_HTTP_USER_AGENT`; optional `NEXUS_TEST_OPENFIGI_API_KEY` |
| `courtlistener` | `NEXUS_TEST_COURTLISTENER_API_TOKEN` |
| `anthropic` (billable) | `NEXUS_TEST_ANTHROPIC_API_KEY` |

Not named: skip. Named but incomplete or misspelled: **fail**. Only that
provider's hosts are opened, only while its fixture is active. A test that needs
a database and a provider needs both authorizations.

## Writing tests

- **Offline:** use fakes and `httpx.MockTransport`. An incomplete mock fails.
- **Database:** request `db_session`. Never build an engine or call `get_settings()`
  for a URL.
- **Route:** `get_db` is always replaced, so an undeclared query fails. Offline,
  request `offline_db` and declare each lookup (`expect_missing`, `expect_query`);
  add `unused_storage` where the storage client is resolved but must not be used.
  A test that asserts what a real query returns is marked
  `@pytest.mark.requires_database` instead, per test.
- **Live provider:** request the provider's fixture from
  `tests/integration/conftest.py`, or add one that uses `live_provider(...)` and
  list its hosts in `PROVIDER_HOSTS`.

## Route tests

Of 27 route tests that once failed with no database, 20 now run offline against
`tests/route_isolation.py` and 7 stay gated because they assert what a real query
returns. The gated names are listed in `tests/unit/test_test_isolation.py`.
`tests/test_route_contracts.py` checks parameter forwarding and serialization for
those routes on synthetic rows; it says nothing about query correctness. CI sets
no database, so it reports the 7 as skipped.
