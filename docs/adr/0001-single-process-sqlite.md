# ADR 0001: One process, one SQLite file

**Status:** accepted · 2026-12

## Context
The platform runs about 8 scheduled jobs a day for one user. It runs on a Raspberry Pi that
already hosts Pi-hole, Home Assistant, three websites and the Money app, on a 64 GB SD card
with about 14 GB free. Its RAM is unknown, so we assume it is tight. The usual "agent
platform" stack (Postgres, Redis, a queue, a vector DB, separate workers) would cost more
memory and SD-card writes than the workload itself.

## Decision
- A single Python process runs the scheduler, a 2-thread worker pool, the web server and the Slack socket.
- State is one SQLite database in WAL mode, managed by Alembic. Search uses FTS5, not embeddings.

## Consequences
- **Good:**
  - Measured on amd64: about 72 MB idle, about 140 MB peak during a 2,600-item news run. One container, a backup that is a single file, nothing to keep in sync.
  - Tests run the real database in about 15 s.
- **Bad:**
  - No horizontal scaling.
  - A long-running agent occupies one of two workers.
  - SQLite allows only one writer at a time. Every write is short, and `busy_timeout` is 10 s.
- **Revisit when:** more than about 20 agents run, several people use it, or runs need to happen in parallel at scale. The `Database` wrapper and SQLAlchemy models move to Postgres by changing `DATABASE_URL`, plus migrating the FTS triggers.
