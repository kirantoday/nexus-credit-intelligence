<!--
PROPOSED — not yet appended to ARCHITECTURE_DECISIONS.md (append-only).
On acceptance it is appended verbatim with Status "Accepted".
-->

## ADR-023: A second, non-database container to run the database tests in CI

**Date:** 2026-12-22
**Status:** Proposed. The requesting collaborator chose this design (Phase 2B.3a).
**The repository maintainer's acceptance is required before the test workflow is
activated.** Nothing has run.

**Context**
ADR-022 allows one disposable Dockerized PostgreSQL and anticipates running the
integration suite, as a separately authorized step. It does not say how the test
process is isolated. `PLAN.md` keeps every other use of Docker to packaging the
backend. The bootstrap job shares its runner with Docker access and credential
files, and database roles do not protect either from code running there.

**Decision**
For that workflow only, allow one further container that runs pytest:

- built on the runner from a digest-pinned Python base, before any credential
  exists, containing only named repository directories and test dependencies;
- not a database, and never used to build or run the application;
- an unprivileged user, read-only root filesystem, no capabilities, no privilege
  escalation, no mount of any kind and no Docker socket;
- joined only to the database container's network namespace, after that
  container has been disconnected from every network, so both see loopback alone
  and ADR-022's loopback condition still holds;
- given the test role's password and run identifiers, and nothing else;
- removed at the end of the job.

Every other condition of ADR-022 is unchanged.

**Alternatives considered**

| Alternative | Why not chosen |
|---|---|
| pytest on the runner, same user | The tests could reach Docker and credential files |
| pytest as a separate Linux user with a firewall | No new Docker use, but world-readable runner files stay visible and the boundary rests on runner configuration. It is the fallback if this ADR is declined |
| Containerize the whole bootstrap too | Changes the proven bootstrap path for no added protection of the tests |

**Limits**
A container is not a complete security boundary: it shares the runner's kernel.
Dependencies are installed from PyPI without a lock file at image build time, when
the network is available. The suite checks its own restrictions from inside, which
catches configuration mistakes and not code written to remove the checks. Runtime
behaviour is unverified.

**Removal**
Delete the test workflow template, `Dockerfile.tests` and `boundary.py` with their
tests. No image or container outlives a run.
