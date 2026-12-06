# Operations runbook

## Where to look

| Question | Look at |
|---|---|
| Is everything OK? | Dashboard **Overview** (`/`): platform pill, 24 h tiles, per-agent health. Or `curl 127.0.0.1:8090/readyz`. |
| Why did a run fail or degrade? | Overview → the agent → the execution. The **trace** lists every step, HTTP call, tool call, LLM attempt and notification with status, duration and detail. The error and redacted traceback are at the top. |
| Are we near LLM quotas? | **LLM usage** (`/llm`): per-model eligibility (key / cooldown / RPM / RPD), 14-day tokens stacked by provider, and recent calls. CLI: `agentplat providers`. |
| Did Slack get the message? | **Notifications**: status is `sent`, `dry_run` (Slack not configured or channel missing), `failed` (with the Slack error) or `suppressed` (daily alert cap). |
| What runs next? | **Schedule** |
| Find an old story or paper | **Data**: full-text search over news and reading |

### Health states

| State | Meaning |
|---|---|
| `healthy` | The last run succeeded |
| `new` | The agent has never run |
| `degraded` | The last run succeeded without a dependency, usually no LLM available |
| `stale` | No success within twice the schedule interval |
| `failing` | The last run failed |
| `paused` / `disabled` | Operator action |

Repeated failures post one alert to `#agent-ops`. The threshold is
`alerts.consecutive_failures`, default 2, and the alert isn't repeated until the agent has
recovered.

## Routine tasks

The dev stack is `compose.yaml`. On the Pi, add `-f compose.prod.yaml` to each compose
command.

```bash
docker compose exec agentplat agentplat run shopping --mode watch   # run now (foreground)
docker compose exec agentplat agentplat providers --ping            # check LLM keys and model IDs
docker compose exec agentplat agentplat check-config                # after editing YAML
scripts/backup.sh                                                    # extra backup (daily at 03:30 anyway)
scripts/restore.sh data/backups/agentplat-<ts>.db                    # stops, restores, verifies, starts
docker compose logs -f agentplat | grep '"level": "error"'
```

- **Config edits apply on the next run.** Manifests are re-read per execution; schedules resync every 5 minutes.
- **`.env` edits need** `docker compose up -d`. `restart` keeps the old environment.
- **Pause an agent:** use the dashboard button or `/agents pause <id>`. The pause persists in the database.
- **Disable an agent permanently:** set `enabled: false` in its YAML.

## Troubleshooting

| Symptom | Likely cause → fix |
|---|---|
| Every agent is `degraded` | No LLM key, or every model is cooling down. Check `/llm`. A 401 means a bad key, with a 1-hour cooldown. |
| `Unknown model` / 404 from a provider | The provider renamed a model. Update `model:` in `config/providers.yaml` and run `providers --ping`. |
| Gemini always says quota exhausted | The free tier allows about 20 requests/day **per model per project**. Make sure the key's project isn't shared with another app (OpenClaw used one). |
| Messages show `dry_run` | Missing `SLACK_BOT_TOKEN` or channel ID, or the bot isn't invited to the channel. Slack's `not_in_channel` error appears on the notification. |
| `/agents` says "not authorised" | Add the member ID it prints to `SLACK_ALLOWED_USER_IDS`, then `docker compose up -d`. |
| Slash commands do nothing | The socket is down. Check `slack_socket_connected` and `/readyz` → `slack.socket_connected`, and that `SLACK_APP_TOKEN` (xapp-) has `connections:write`. |
| Finance fails with `SourceUnavailable` | The Money app is down or unreachable, or the token doesn't match. On the Pi, both containers must be on the `web` network, and `AGENT_API_TOKEN` must equal `MONEY_API_TOKEN`. A 404 from Money means its token is unset. |
| Finance says NAVs "may not have refreshed" | Money's NAV refresh isn't running. The agent reports staleness rather than guessing. |
| A watched product shows `robots` / `captcha` / `blocked` | The retailer disallows automated access to that page. That's by design: remove the watch, or rely on the deal feeds. |
| News shows the same story twice | The clustering threshold (`cluster_threshold`, default 0.42) is too strict for that headline pair. Lowering it risks false merges. |
| `database is locked` in logs | Another process holds a long write, such as a manual `sqlite3` session. Close it. |
| Container restarts in a loop with `unable to open database file` | `./data` isn't writable by the container user. Set `AGENTPLAT_UID`/`AGENTPLAT_GID` to the owner of `./data`. |

## Metrics and alerting (optional)

`/metrics` is Prometheus format, behind Basic auth when a password is set. Locally:

```bash
docker compose --profile observability up -d
# Grafana at http://127.0.0.1:3300 → dashboard "agentplat overview"
```

Suggested alert rules:

- `agent_health == 0` for 30 m
- `increase(llm_requests_total{status="rate_limited"}[1h]) > 20`
- `database_up == 0`
- `slack_socket_connected == 0` for 15 m
