# ADR 0002: In-process APScheduler 3, rebuilt from manifests

**Status:** accepted · 2026-12

## Context
Schedules live in each agent's YAML so that adding an agent never touches orchestration
code. Options were system cron plus a CLI, Celery beat, or APScheduler 3 or 4.

## Decision
- Use APScheduler 3's `BackgroundScheduler` with an **in-memory** job store.
- Every 5 minutes, and at start, the scheduler re-reads `config/agents/*.yaml` and rebuilds the agent jobs, so editing a cron expression needs no restart.
- Job settings are `coalesce=True` and `max_instances=1`, with a 1-hour misfire grace.
- The runtime's per-agent lock is the real guarantee against overlapping runs. Run history lives in `executions`, not in the scheduler.

APScheduler 4 was still pre-release, and Celery needs a broker.

## Consequences
- **Good:** no extra processes, cron syntax is validated when the manifest loads, and the dashboard shows the next run times.
- **Bad:** a run that would have happened while the container was down for more than an hour is skipped, not caught up. That's acceptable for digests: tomorrow's digest covers it.
