# ADR 0005: Built-in observability; Grafana/Prometheus optional, Langfuse not used

**Status:** accepted · 2026-12

## Context
The brief asks for first-class observability: per-run traces, LLM usage, failures, health.
The common choices are Langfuse (which needs Postgres and ClickHouse, often more than 2 GB
RAM) or a Prometheus + Grafana + Loki + Tempo stack. Both are heavier than the platform
they would watch, and too heavy for the Pi.

## Decision
- The platform stores its own telemetry in SQLite: `executions`, `execution_events` (step/http/tool/llm/notify spans), `llm_calls` and `notifications`.
- It serves a server-rendered dashboard with no JavaScript framework.
- It also exposes standard interfaces so heavier tools can be added later without code changes:
  - Prometheus `/metrics`;
  - JSON logs with `execution_id`;
  - optional OTLP traces.
- `compose.yaml` has an opt-in `observability` profile (Prometheus + Grafana with a provisioned dashboard) for the laptop.

## Consequences
- **Good:** zero extra memory on the Pi, and a failed run can be fully investigated from one page.
- **Bad:** no long-term metric history unless Prometheus is added. Retention limits trace history to 30 days for events and 90 days for executions.
