<!--
PROPOSED — not yet appended to ARCHITECTURE_DECISIONS.md (append-only).
Follows the ADR-021 convention: on acceptance it is appended verbatim with
Status "Accepted".
-->

## ADR-022: A CI-only exception for a disposable PostgreSQL on GitHub-hosted runners

**Date:** 2026-12-22
**Status:** Proposed. The requesting collaborator approved design and
implementation (Phase 2B.2a). **The repository maintainer's acceptance is
required before the workflow is activated or any database is created.**

**Context**
The offline tests use fakes. They cannot show that the migrations build a
database from empty, or that locking, `SKIP LOCKED`, advisory locks, partial
unique indexes, `ON CONFLICT`, `vector` and `pg_trgm` behave as assumed. The only
existing database is a shared Supabase project that serves production and other
applications (ADR-013); writing test data or draft schema there is unacceptable,
including in a separate schema. ADR-001 and `CLAUDE.md` prohibit local and
Dockerized PostgreSQL.

**Decision**
Allow one Dockerized PostgreSQL, only where all of the following hold:

- a GitHub-hosted temporary runner, started by the reviewed workflow;
- a new instance for each authorized run, on `tmpfs`, published to loopback only;
- synthetic data only;
- test-only configuration, with no production or application database settings,
  no repository secrets and no provider credentials;
- disposal at the end of the job, and with the runner.

Everything else is unchanged: no local PostgreSQL, no Docker Compose database, no
persistent test database, no SQLite, and Supabase PostgreSQL everywhere the
application runs. ADR-001 is amended only by this exception. ADR-013 still
governs every real database: the `nexus` schema rules apply inside the
disposable one too, and nothing here authorizes a change to the shared project.

**Safeguards** (`backend/tests/ci_database/`)

- A separate profile with no URL input; the existing test guards are unchanged.
- A start-up-only server nonce (`cluster_name`) and a database comment marker.
- Provisioning refuses any server that is not untouched, uses a plain
  `CREATE DATABASE`, and can only mark the database it just created.
- Separate bootstrap, migration and test roles.
- Fixed migration stages; no `head`, no free-form target, no downgrade.
- A test-only Alembic environment that reads no application configuration.

**Alternatives considered**

| Alternative | Why not chosen |
|---|---|
| Shared project, or another schema in it | Not isolation |
| Separate disposable Supabase project | Fits the existing rules and stays the alternative; needs stored credentials, manual lifecycle and possibly cost |
| Local PostgreSQL or Docker | Developer machine is small; an unrelated server already runs; harder to reproduce |
| Local Supabase stack | Far more services than the database needs |
| Offline mocks only | Cannot verify database behaviour |

**Compatibility limits**
The image matches the reported production versions (PostgreSQL 17.6, pgvector
0.8.0, pg_trgm 1.6) but is not Supabase: no pooler, different roles and
defaults, different hardware. A check on a real Supabase target is still needed
before any production rollout. The pinned image is an older patch release; it is
kept for version parity and only ever holds synthetic data on loopback.

**Security implications**
Profile checks read environment variables and can be forged deliberately. Steps
of one job share a machine, so a step with Docker access could reach the
container: role separation limits mistakes, not hostile code. A collaborator who
can push a `ci-database/**` branch can change the workflow itself.

**Cost**
Standard GitHub-hosted runners only. Included minutes and pricing for this
repository are unverified.

**Rollback**
Delete the workflow and `backend/tests/ci_database/` with their tests, the
template and this ADR. No database or external resource outlives a run.

**Approval requirements**
Each of these is separate: maintainer acceptance of this ADR; activation of the
workflow and the first run; applying drafts 0021–0023 (disposable database
only); running the integration suite; anything touching production.
