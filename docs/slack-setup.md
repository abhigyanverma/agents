# Slack setup (about 5 minutes)

The app uses **Socket Mode**: the platform opens an outbound WebSocket to Slack. There is
no public URL, no tunnel route and no inbound port, so it works identically on the laptop
and the Pi.

1. Go to https://api.slack.com/apps → **Create New App** → **From an app manifest** → pick
   your workspace → paste [`slack/manifest.yaml`](../slack/manifest.yaml) → Create.
2. **Basic Information → App-Level Tokens → Generate**. Name it `socket` and add the scope
   `connections:write`. Copy the `xapp-…` token into `SLACK_APP_TOKEN`.
3. **Install App → Install to Workspace**. Copy the *Bot User OAuth Token* (`xoxb-…`) into
   `SLACK_BOT_TOKEN`.
4. Create channels (names are suggestions): `#briefing #ai-news #deals #finance #reading
   #agent-ops`. In each one, run `/invite @agents`. Copy each channel ID into the matching
   `SLACK_CHANNEL_*` variable. Use private channels for `#finance` at least.
5. Copy your member ID into `SLACK_ALLOWED_USER_IDS`. Commands from anyone else get a
   refusal that shows their ID, so you can add trusted people later.
6. Run `docker compose restart`. The dashboard header should show **Slack connected**, and
   `/agents status` should answer in Slack.

## Commands

| Command | Does |
|---|---|
| `/agents` or `/agents status` | Health of every agent, last success, next run |
| `/agents run news [daily\|weekly]` | Queue a run now |
| `/agents pause shopping` · `/agents resume shopping` | Operator pause, which persists across restarts |
| `/agents history finance` | Last 10 executions with links to traces |
| `/reading` · `/reading done\|save\|dismiss` · `/reading backlog` | Today's pick, feedback, saved items |
| `/watch https://www.croma.com/... under ₹45k` | Watch a product page with a target price |
| `/watch Garmin Edge 840 below 35000` | Watch words in the deals feeds |
| `/watch remove #12` · `/watchlist` | Manage watches |
| `/topics` | Configured news topics |

The reading message's buttons (Done / Save / Dismiss) record feedback. Each click is
idempotent: Slack retries and double-clicks count once.

## Scopes and why

`chat:write` lets the app post, `commands` enables slash commands, and
`app_mentions:read` lets it reply when @mentioned. The app requests nothing else: it
cannot read channel history.
