# agentplat

A self-hosted platform that runs personal AI agents on a schedule and reports to Slack.
It is one container with SQLite, an LLM gateway that uses free-tier models, and a built-in
observability dashboard. It is lean enough for a Raspberry Pi.

| Agent | What it does | When | Slack channel |
|---|---|---|---|
| **news** | Collects AI/tech news from about 12 feeds, removes duplicates, clusters the same story across outlets, ranks it against your topics and sends a short brief. Sends a weekly themes review on Sundays. | 07:00 daily; Sun 09:00 | `#ai-news`, `#briefing` |
| **shopping** | Checks watched product URLs for genuine price drops (against its own 30-day history), target prices and restocks. Builds an evening digest from deal RSS feeds. **Never buys anything.** | every 6 h; 19:00 | `#deals` |
| **finance** | Reads your portfolio from the Money app's read-only endpoint and summarises allocation, concentration, movers, stale data and market moves. Runs locally with **no LLM**, and shows percentages only by default. | 08:30 Tue–Sat; Sun 10:00 | `#finance` |
| **reading** | Picks **one** paper or post a day from arXiv, Hugging Face Papers and selected blogs, with a short "why read this" note. It learns from your Done / Save / Dismiss clicks. | 08:00 | `#reading` |

```
Slack ◀── outbound WebSocket (Socket Mode) ──┐
                                              │
 ┌──────────────── agentplat container ───────┴────────────────────┐
 │ APScheduler ─▶ Runtime ─▶ Agent.run(ctx) ─▶ tools (SafeHttp)    │
 │                  │            │                                 │
 │                  │            └─▶ LLM gateway ─▶ Groq / Gemini /  │
 │                  │                 (fallback,     OpenRouter /    │
 │                  │                  quotas, cache) Cloudflare     │
 │                  └─▶ executions · events · llm_calls (SQLite)     │
 │ FastAPI: dashboard · /metrics · /healthz · /readyz · JSON API    │
 └──────────────────────────────────────────────────────────────────┘
```

## Quick start (laptop)

```bash
cp .env.example .env              # fill in what you have; everything is optional
docker compose up -d --build      # http://127.0.0.1:8090
docker compose exec agentplat agentplat run news --mode daily
```

With no keys the platform still runs:
- Agents produce **degraded** output: extractive summaries in place of LLM ones.
- Slack messages are stored as **dry-run**, and you can read them on the dashboard's Notifications page.

Add keys as you get them. Run `docker compose restart` to pick them up.

## Documentation

| | |
|---|---|
| [docs/onboarding.md](docs/onboarding.md) | **Start here.** Every credential, where to get it, and what it unlocks |
| [docs/setup.md](docs/setup.md) | Local development, tests, CLI |
| [docs/slack-setup.md](docs/slack-setup.md) | Create the Slack app from the manifest in five minutes |
| [docs/architecture.md](docs/architecture.md) | Components, data flow, data model, security model |
| [docs/adr/](docs/adr/) | Decision records: why SQLite, APScheduler, our own gateway, Socket Mode, built-in observability |
| [docs/operations.md](docs/operations.md) | Runbook: dashboard, metrics, alerts, backup/restore, troubleshooting |
| [docs/deployment-raspberry-pi.md](docs/deployment-raspberry-pi.md) | Pi deployment, upgrade and rollback (**not deployed yet**) |
| [docs/adding-an-agent.md](docs/adding-an-agent.md) | One YAML manifest plus one Python class |
| [docs/roadmap.md](docs/roadmap.md) | Known limitations and what's next |

## Guarantees

The code enforces these guarantees, and tests cover each one:

- **No purchases, no writes to financial records.**
  - The shopping agent has no checkout code path.
  - The Money integration is a GET-only endpoint behind a bearer token. That endpoint refuses requests that arrive through the public Cloudflare tunnel.
- **Private data never reaches a third-party LLM.**
  - The finance agent uses no LLM.
  - Agents marked `private_data` can only use providers flagged `private_ok`, and none are flagged by default.
  - If no provider is cleared, the gateway refuses the request rather than falling back.
- **Web content is untrusted.**
  - Prompts wrap fetched text in delimiters, after a preamble that tells the model to treat it as data.
  - Outbound HTTP blocks private-network targets, checking every redirect hop.
  - Fetches honour robots.txt, back off on CAPTCHAs, 401/403 and 429, and identify themselves honestly.
- **Secrets stay out of logs and the database.**
  - A redaction filter runs on every log record and every stored error.
  - `.env` is git-ignored, and CI runs gitleaks.
- **Every run is traceable.** Each execution stores:
  - its steps, HTTP calls and LLM calls, with model, tokens, latency and outcome;
  - its notifications and any errors with tracebacks.
