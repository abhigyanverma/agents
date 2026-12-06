# Architecture

## Shape

The platform is one Python process in one container, using one SQLite file. Inside it:

- an in-process scheduler;
- a small worker pool;
- a FastAPI server for the dashboard, API and metrics;
- an outbound Slack socket.

There is no broker, no Redis, no vector DB and no inbound internet exposure. For why, see
[ADR 0001](adr/0001-single-process-sqlite.md).

```mermaid
flowchart LR
  subgraph container[agentplat container]
    S[APScheduler<br/>cron from manifests] --> R[Runtime<br/>locks · retries · deadline]
    CMD[Slack commands<br/>/agents run ...] --> R
    UI[Dashboard / API<br/>Run now] --> R
    R --> A[Agent.run ctx]
    A -->|ctx.tool| T[Tools<br/>rss · arxiv · product_page · money · quotes]
    T --> H[SafeHttp<br/>SSRF guard · robots · per-host spacing]
    A -->|ctx.llm| G[LLM gateway<br/>route → model fallback]
    A -->|ctx.notify| N[Notifier<br/>dedupe · rate cap · dry-run]
    R & A & G & N & H --> DB[(SQLite WAL<br/>executions · events · llm_calls · domain data)]
    DB --> UI
    M[/metrics/] -.-> P[(Prometheus optional)]
  end
  H --> Web[(Feeds · arXiv · retailers · Yahoo)]
  H --> Money[Money app<br/>GET /api/agent/portfolio]
  G --> LLM[(Groq · Gemini · OpenRouter · Cloudflare)]
  N --> Slack[(Slack Web API)]
  Slack <-.Socket Mode.-> CMD
```

## Execution lifecycle

```mermaid
sequenceDiagram
  participant Sch as Scheduler / Slack / UI
  participant Rt as Runtime
  participant Ag as Agent
  participant DB as SQLite
  Sch->>Rt: submit(agent, trigger, params)
  Rt->>Rt: paused? disabled? already running?
  Rt->>DB: executions row (queued)
  Rt->>Rt: re-read manifest, validate params
  Rt->>DB: status running
  loop attempts ≤ retry.max_attempts (retryable errors only)
    Rt->>Ag: run(ctx, params)
    Ag->>DB: events: step / http / tool / llm / notify (each with status, ms, detail)
  end
  Rt->>Rt: validate AgentOutput
  Rt->>DB: final status, counters, tokens, cost, error + traceback (redacted)
  Rt->>Rt: metrics, health refresh, ops alert after N consecutive failures
```

`AgentContext` is the only thing an agent touches:

| Member | What it enforces |
|---|---|
| `ctx.tool(name, ...)` | Only tools listed in the manifest. Each call is a span with timing and outcome. |
| `ctx.llm.structured(task, prompt, Model)` | Task → route mapping, the call/token budget, privacy rules, JSON validation with one repair attempt |
| `ctx.notify.send(purpose, ...)` | Purpose → channel mapping from the manifest, dedupe keys, the daily alert cap |
| `ctx.memory` | Per-agent key/value store (weights, cursors) |
| `ctx.db()`, `ctx.count()`, `ctx.span()`, `ctx.event()` | Data access and observability |
| `ctx.check_deadline()` | Cooperative timeout from `budget.timeout_s` |

## LLM gateway

[ADR 0003](adr/0003-own-llm-gateway.md) explains why the gateway is built in. Agents ask for
a **task** (for example `summarise`), never a model. The manifest maps the task to a
**route**, and `config/providers.yaml` maps the route to an ordered list of models.

For each model in order, the gateway checks that:

1. its API key is present;
2. it is cleared for privacy: when the agent has `private_data: true`, the provider must be `private_ok`, which no provider is by default;
3. its training policy is allowed by the agent;
4. it is not in cooldown;
5. it is within its RPM and RPD budget, counted from the `llm_calls` table, so the count survives restarts.

Then it calls the model's OpenAI-compatible `/chat/completions` endpoint:

- **429** → cooldown, honouring `Retry-After`, then the next model.
- **401/403** → a 1-hour cooldown, so a bad key doesn't burn every run.
- **5xx** → backoff, up to 3 attempts.
- **Invalid JSON** → one repair prompt, then the next model.
- **Success** → the response is cached for 72 h.

The cache key ignores which model answered, so a fallback still fills it.

When no model is available, agents degrade instead of failing:
- News sends extractive summaries.
- Reading uses the abstract.

The run is marked `degraded`, and the agent's health shows it.

## Data model (SQLite, Alembic-managed)

| Group | Tables |
|---|---|
| Operations | `agent_state` (pause/disable, alert streak), `executions`, `execution_events`, `llm_calls`, `llm_cache`, `notifications`, `slack_events` (inbound idempotency) |
| Agent state | `agent_memory`, `preferences`, `feedback` |
| News | `news_clusters`, `news_articles`, plus the `news_fts` FTS5 index |
| Shopping | `products` (URL or query watches), `price_points`, `deals` |
| Finance | `portfolio_snapshots` (private: excluded from exports by default) |
| Reading | `reading_items`, plus the `reading_fts` FTS5 index |

The database runs in WAL mode with `busy_timeout` 10 s and foreign keys on. Retention runs daily and is configured in `config/platform.yaml`:

- 30 days for events;
- 90 days for executions, LLM calls and notifications;
- 120 days for news and 60 days for deals;
- 2 years for price history.

Backups use SQLite's online backup API, followed by `PRAGMA integrity_check`, keeping the last 14.

## Security model

| Threat | Control |
|---|---|
| Prompt injection from fetched pages | A preamble tells the model the content is data. Content is wrapped in `<<<DATA … DATA>>>` and sanitised: markup is stripped, phrases that address the model are defused, and our own delimiter is neutralised so content can't close the block. LLM output can only fill a Pydantic schema and never triggers tools. |
| SSRF (watch URLs come from Slack) | http/https only. Private, loopback and link-local targets are blocked unless allowlisted (only the Money host). Redirects are followed manually and every hop is re-checked before it is requested. |
| Retailer terms of service / bot rules | Domain allowlist (Amazon is excluded by its Conditions of Use). robots.txt is honoured. CAPTCHA pages, 401/403 and 429 stop work without retrying. A real User-Agent is sent with per-host spacing. |
| Financial data leakage | The finance agent has no LLM, and amounts are hidden in Slack by default. The Money endpoint is read-only, token-authenticated and refused through the tunnel. Exports exclude portfolio data unless asked. |
| Unauthorised Slack use | Deny-by-default `SLACK_ALLOWED_USER_IDS`. Socket Mode, so there is no public endpoint to forge. |
| Dashboard misuse | Bound to 127.0.0.1. Optional Basic auth. State-changing POSTs require a same-origin `Origin` header (CSRF). |
| Secret leakage | Secrets live only in env vars (`SecretStr`). A redaction filter runs on logs and stored errors. `.env` is git-ignored. CI runs gitleaks. |
| Supply chain | Hash-pinned lock files with `--require-hashes`, pip-audit in CI, Dependabot, non-root read-only container, `cap_drop: ALL` |

## Observability

The full guide is [operations.md](operations.md). In summary:

- **Dashboard:** agents, executions with full traces, LLM usage by provider and day, notifications, schedule, data search.
- **Prometheus `/metrics`:**
  - `agent_executions_total`, `agent_execution_duration_seconds`, `agent_health`
  - `llm_requests_total`, `llm_tokens_total`, `llm_provider_available`
  - `notifications_total`, `external_http_requests_total`
  - `executor_queue_depth`, `database_up`, `slack_socket_connected`
- **Logs:** structured JSON with `agent` and `execution_id` on every line.
- **Traces:** optional OTLP export (`OTEL_EXPORTER_OTLP_ENDPOINT`).
- **Grafana:** a dashboard JSON ships in `deploy/grafana`.
