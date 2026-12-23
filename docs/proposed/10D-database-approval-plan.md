# Milestone 10D — Database approval packet: migrations 0021, 0022 and 0023

**DRAFT — PENDING PROJECT OWNER APPROVAL**

Preparing this document was authorized. **Running anything in it is not.** No
migration has been applied, rendered against a database or promoted by this
work, and no database was contacted.

> **Revision note (Phase 2A.2A).** This replaces the earlier version of this plan,
> which covered 0021 and 0022 only and proposed testing against the shared
> schema. Nothing in the earlier version was approved, and no earlier approval
> included 0023. The dated review in
> `10D2-migration-review-and-approval-packets-2026-11-02.md` is kept as a record
> of what was reviewed then.

> **Revision note (Phase 2B.2a).** Test counts and code findings were corrected
> against current source, and section 11 was added. Testing on a disposable CI
> database and migrating a real database are **separate approvals**. Nothing in
> sections 1–10 is changed into an approval, and section 11 approves no production
> migration.

## 1. Executive summary

- **Purpose.** The embedding feature (10D.2) needs a public-document allowlist, an
  embedding job queue, per-chunk vectors and a provider call ledger.
- **Why 0022 is not enough.** 0022 creates the job table without retry delays,
  operator holds or the `held` status. The current ORM model maps six columns
  that only 0023 adds, so at 0022 the worker, held-job release and most of the
  embedding database tests would fail.
- **Why 0023 is required.** It adds those columns, the `held` status, three
  constraints and the blocker index the claim query is written for.
- **Requested for approval:** (a) an ADR-013 exception for one disposable test
  database; (b) applying 0021 → 0022 → 0023 to it, one at a time; (c) running the
  two guarded embedding test files against it.
- **Not requested:** any change to the shared or production database, promotion
  of the drafts in Git, running a worker, a provider call, deployment, or
  revision 0024.

## 2. Migration inventory

All files are in `backend/alembic/drafts/`, which Alembic does not scan. The
active head in the repository is `0020`. That says nothing about which revision
any deployed database is at.

### 0021 — `0021_public_document_approval.py`

| Item | Content |
|---|---|
| Depends on | `0020` |
| Purpose | Server-controlled allowlist of documents that may be embedded |
| New objects | Table `nexus.public_document_approval`; index on `research_document_id`; partial unique index (one unrevoked approval per document) |
| Modified objects | None. Adds a foreign key to `research_document` |
| Constraints | Page-reference basis; two SHA-256 formats; lineage required for converted files; revocation fields set together; non-empty basis |
| Runtime users | `approve_public_document`, eligibility checks |
| Upgrade | Additive. Foreign-key creation briefly locks `research_document` against writes |
| Downgrade | Drops the table and indexes. **Deletes all approval records** |

### 0022 — `0022_document_embeddings.py`

| Item | Content |
|---|---|
| Depends on | `0021` |
| Purpose | Job queue, vectors and call ledger |
| New objects | `document_embedding_job`, `document_chunk_embedding` (`vector(1024)`), `embedding_call_log` and their indexes |
| Modified objects | None. Foreign keys to `research_document`, `document_extraction`, `document_chunk`, `provenance` |
| Constraints | Job status without `held`; error class; positive dimension and attempts; `vector_dims(embedding) = dimension`; fingerprint format; one active job per extraction, model and version |
| Runtime users | Embedding service and worker (not sufficient on their own) |
| Upgrade | Needs the `vector` extension reachable by unqualified name (section 5) |
| Downgrade | Drops the three tables. **Deletes all vectors, jobs and the cost ledger** |

### 0023 — `0023_embedding_job_scheduling.py`

| Item | Content |
|---|---|
| Depends on | `0022` |
| Purpose | Durable retry delays and operator holds |
| New objects | Index `ix_document_embedding_job_provider_wide` |
| Modified objects | `document_embedding_job` only: `retry_not_before`, `provider_wide`, `hold_reason`, `held_at`, `released_at`, `released_by`; status check replaced to allow `held`; active-job unique index replaced to include `held` |
| Constraints | A held job has a reason; a delay only while `pending`; `provider_wide` only while `pending` or `held` |
| Runtime users | Claim, stale recovery, hold and release |
| Upgrade | Existing rows need no backfill. Lock duration is unverified |
| Downgrade | **Aborts if any `held` job exists.** Otherwise **discards delay, hold and release history** |

## 3. Compatibility matrix

Static expectations from reading the code. **Nothing here is runtime-verified.**

| Component | 0020 | 0021 | 0022 | 0023 |
|---|---|---|---|---|
| Existing web API | works | works | works | works |
| Approve / revoke document | fails | works | works | works |
| Embedding worker | fails (after writing a start audit) | fails (same) | fails: missing columns | expected to work |
| Held-job release | fails | fails | fails: missing columns | expected to work |
| Embedding database tests (14: 8 repository, 6 concurrency) | refused by guard | refused by guard | refused by guard | expected to pass |
| Draft migration unit tests | pass with drafts unpromoted, independent of any database ||||

Requested-but-refused tests **fail**; they do not skip.

## 4. Database isolation prerequisites

**None of these is satisfied today.**

1. An ADR-013 exception for a disposable database, and a new ADR recording it.
   (CLAUDE.md forbids local PostgreSQL; ADR-013 places Nexus in a shared project.)
2. Written approval of the specific target, its owner and its deletion date.
3. Synthetic data only. No production copy.
4. A restricted role for the tests. It needs the `nexus` tables and nothing
   belonging to any other application. No migration currently grants anything.
5. A **direct** connection. The guard refuses the shared pooler host and port
   6543. Direct hosts may be reachable over IPv6 only: unverified.
6. A marker on the target, set by its provisioner, for example
   `COMMENT ON DATABASE <name> IS 'nexus-disposable:<16+ random characters>'`.
   Whether the provisioning role may do this on Supabase is unverified. If it
   cannot, the guard refuses and this mechanism needs a decision.
7. Dedicated configuration in the process environment, never a `.env` file.
   Synthetic example:

```
NEXUS_ALLOW_EMBEDDING_DB_TESTS=1
NEXUS_EMBEDDING_TEST_DATABASE_URL=postgresql+psycopg://test_role:EXAMPLE@db.example-ref.supabase.co:5432/postgres?sslmode=require
NEXUS_EMBEDDING_TEST_EXPECTED_HOST=db.example-ref.supabase.co
NEXUS_EMBEDDING_TEST_EXPECTED_DATABASE=postgres
NEXUS_EMBEDDING_TEST_CONFIRM_DISPOSABLE=disposable:db.example-ref.supabase.co/postgres
NEXUS_EMBEDDING_TEST_MARKER=nexus-disposable:EXAMPLE_EXAMPLE_0001
```

**Guard behaviour** (`backend/tests/integration/embedding_db_guard.py`): without
the opt-in the tests skip. With it, anything missing, ambiguous, mismatched or
unverifiable fails before any write. There is no fallback to `DATABASE_URL`,
`DIRECT_DATABASE_URL`, application settings or a `.env` file. After connecting it
checks, read-only, the database name, the marker, that the recorded revision is
exactly `0023`, and the tables, columns, constraints and indexes.

**Limits.** The guard cannot prove a marked database is disposable. It cannot see
application database settings that exist only in a `.env` file. A DNS alias to
another server is caught only by the marker.

**Other tests (updated in Phase 2A.2A.1).** The remaining integration tests and
the database route tests no longer use `DATABASE_URL` or `.env`. They require the
separate `NEXUS_ALLOW_DB_TESTS` / `NEXUS_TEST_*` contract described in
`backend/tests/README.md`, which does not authorize the embedding tests (and vice
versa). Granting it is its own decision.

## 5. Preflight checklist (future, separately authorized)

- [ ] Target identity confirmed from the database itself, not from a URL.
- [ ] `nexus.alembic_version` on the target (the repository head is not evidence).
      A new database needs `0001`–`0020` applied first; that is part of the approval.
- [ ] Expected starting tables present; no object already uses a new name.
- [ ] PostgreSQL version supports `gen_random_uuid()` and partial indexes.
- [ ] `vector` installed: record version and **schema**. The drafts and runtime
      SQL name `vector` without a schema, and the session search path is
      `nexus,public`. Migration 0001 targets `public` but does not move an
      existing extension. An extension in another schema would break 0022.
- [ ] Pooled connections honour the search-path option (matters later, not for tests).
- [ ] Migration role and test role privileges listed.
- [ ] Existing data checked against the new constraints (expected: no rows).
- [ ] Backup taken and a restore rehearsed, if the data matters at all.
- [ ] No embedding worker running anywhere.
- [ ] `DIRECT_DATABASE_URL` set explicitly to the target. Alembic **falls back to
      `DATABASE_URL`** and reads `backend/.env`; run from a clean environment.

## 6. Proposed upgrade sequence (not executed)

`backend/alembic/env.py` runs all revisions of one invocation in **one**
transaction, so apply one revision per invocation and check between them.

The drafts are not discoverable. The proposed method is a temporary scripts
directory **outside the repository** containing copies of `env.py`, `versions/`
and the three drafts. This method is untested. Do not move the drafts in Git.

1. Obtain all approvals in section 9.
2. Establish and verify the isolated target.
3. Complete section 5.
4. Apply `0021`.
5. Verify: table and both indexes in `nexus`; revision `0021`.
6. Apply `0022`.
7. Verify: three tables; vector column width 1024; revision `0022`.
8. Apply `0023`.
9. Verify: six columns, four checks, two replaced or new indexes; revision `0023`.
10. Run only
    `pytest tests/integration/test_document_embedding_repositories.py
    tests/integration/test_embedding_claim_concurrency.py`
    with the section 4 variables.
11. Review the results before anyone considers enabling a worker.

**Stop** after any revision if there is an error, an unexpected revision, any
object outside `nexus` (other than pre-existing extensions), or a lock wait.

**Repository promotion is separate.** Moving the drafts into `versions/` requires
updating `test_embedding_migration_drafts.py` (drafts not discovered, head
`0020`) and `test_embedding_scheduling_migration_draft.py` in the same change.

## 7. Rollback and recovery

Downgrades destroy data. They are not harmless or automatically reversible.

| Step | What is lost or blocks |
|---|---|
| `0023` → `0022` | Delay, hold and release history. Refuses while a held job exists; resolve holds deliberately first |
| `0022` → `0021` | All vectors, jobs and the cost ledger |
| `0021` → `0020` | All approval records (their audit events remain) |

- Stop every worker before any downgrade.
- Code that maps 0023 columns cannot run against 0022: roll code back with it.
- Where the data matters, restore from a verified backup or correct forward
  instead of downgrading.
- **Disposable testing:** delete the database when finished.
- **Production:** no rollout is proposed. It would need its own plan.

## 8. Embedding model and dimensionality

The implementation depends on **1024** dimensions in: draft 0022
(`EMBEDDING_DIMENSION`), `app/embeddings/dimensions.py`
(`EMBEDDING_COLUMN_DIMENSION`), the `DocumentChunkEmbedding` column, the fake and
OpenAI providers, and factory validation. A unit test ties the draft to the code.

The current configuration is `openai` / `text-embedding-3-large` / 1024, approved
in ADR-021's amendment for **local development only**. ADR-021 is **Proposed**.
Model and width beyond local development are unresolved. A different width needs
a new column or table and re-embedding.

## 9. Decisions requested (none is approved)

| # | Decision | Status |
|---|---|---|
| 1 | ADR-013 isolation exception | Pending |
| 2 | Acceptance of ADR-021 | Pending |
| 3 | Model and dimensions beyond local development | Pending |
| 4 | Promotion of migrations 0021–0023 | Pending |
| 5 | Disposable database: who provisions, owns and deletes it, and at what cost | Pending |
| 6 | Permission model for migration and test roles | Pending |
| 7 | Running the guarded database tests | Pending |
| 8 | Production rollout | Pending |

**Separate future dependency:** a durable provider cooldown (proposed revision
`0024`) is needed before real-provider use. It is **not** part of this approval.
The test guard accepts `0023` only, so adopting `0024` means reviewing it, adding
it to `SUPPORTED_REVISIONS` and listing its required objects.

**Earlier code findings, rechecked against current source (static reading and
offline tests only; no database evidence):**

| Finding | Status in source |
|---|---|
| A superseded worker can overwrite newer job state | Addressed: writes are fenced by claim token (`document_embedding_job_repository.py`). Real-database behaviour unverified |
| A database error can mark a job failed | Addressed: storage failures are classified separately (commit `447570d`; `test_embedding_database_failures.py`) |
| The worker has no schema check of its own | Addressed: `embedding_schema_repository.find_schema_problems` |

## 10. Documentation consistency

| Reference | State |
|---|---|
| `embedding_db_guard.py` and the database test docstring | Updated to require 0023 |
| `10D2-migration-review-and-approval-packets-2026-11-02.md` (0021, 0022) | Historical; supersession notice added |
| `10D2-offline-sql-0020-to-0022-…sql` | Covers `0020`→`0022` only. No rendered SQL exists for 0023 |
| `10D2-addendum-…`, ADR-021 amendment | Historical records; unchanged |
| `backend/alembic/drafts/README.md` | Its first table lists 0021 and 0022; its later section covers 0023. Unchanged |
| `backend/tests/unit/test_embedding_migration_drafts.py` | Guards 0021 and 0022; the 0023 test is separate. Unchanged |

## 11. Disposable CI database (ADR-022, Accepted)

This is an alternative to the Supabase target of section 4 **for testing only**.
Tooling: `backend/tests/ci_database/`. Inactive workflow:
`docs/proposed/10D-ci-database-workflow.yml.template`. Configuration and limits:
`backend/tests/README.md`.

| Step | Approval | State |
|---|---|---|
| Tooling and offline tests | Given (Phase 2B.2a) | Implemented; no database contacted |
| Accept ADR-022 | Repository maintainer | Accepted (approval reported by the collaborator) |
| Offline hardening (Phase 2B.2a.1) | Given | Implemented; not run against PostgreSQL |
| Activate the workflow; one bootstrap run to 0023 (Phase 2B.2b) | Separate | Given and run once (51235678907, success). Accepted by the collaborator; that authorization is spent |
| Offline test enablement (Phase 2B.3a) | Given | Implemented; inactive; nothing run against PostgreSQL |
| Accept ADR-023 (test-runner container, with in-memory `/tmp`) | Repository maintainer | Accepted (approval reported by the collaborator) |
| Accept Phase 2B.3a | Collaborator | Accepted: offline implementation complete, conditional readiness |
| Offline security hardening (Phase 2B.3a.1) | Given | Implemented; inactive; nothing run against PostgreSQL |
| Run the integration and concurrency suite (Phase 2B.3b) | Separate | Pending |
| Promote drafts or migrate any real database | Separate | Not requested |

One authorization covers one run of one reviewed commit; a corrective run needs a
new review. Run 51235678907 showed that released history and drafts 0021–0023
build from empty on PostgreSQL 17.12 with pgvector 0.8.7, and that the bootstrap
checks pass there. It did not test application behaviour, a populated database,
managed Supabase, refusal or failure paths, or downgrades.

The branch `ci-database/6bea1ebb…` and its activation commit are kept as the
record of that run. Do not merge them. Deleting and recreating the branch would
start another run.

**Before any production migration (planned, not authorized):** on a disposable
target with synthetic data at 0020, apply each draft and check existing rows;
inject a failure and confirm the revision is unchanged; rehearse the 0023
downgrade refusal with a held job, then forward recovery; confirm refusal with
unexpected objects and with insufficient privileges; check lock duration with
concurrent activity; repeat on a managed Supabase target.

The guards of section 4 still refuse this database (loopback, no TLS). The suite
reaches it only through the separate CI profile (`backend/tests/README.md`).
