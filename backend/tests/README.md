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
