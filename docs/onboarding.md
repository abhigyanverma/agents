# Onboarding: credentials checklist

Everything is optional. The platform starts with an empty `.env` and gains features as you
add keys. Put values in `.env` (git-ignored, `chmod 600`), never in YAML or code, then run
`docker compose restart`. Run `agentplat providers --ping` to check the LLM keys.

| # | What | Where to get it | `.env` key(s) | Unlocks | Cost |
|---|---|---|---|---|---|
| 1 | **Groq API key** (primary LLM) | console.groq.com → API Keys | `GROQ_API_KEY` | LLM summaries for news, reading previews, weekly themes | Free tier; no card |
| 2 | **Gemini API key** (fallback) | aistudio.google.com → Get API key. **Create a new Google Cloud project for it**: free quota is per project, so don't share it with other apps. | `GEMINI_API_KEY` | Fallback when Groq is rate-limited. The free tier may use prompts for training, so it only receives public news text. | Free tier, about 20 requests/day per model |
| 3 | **Slack app** | [slack-setup.md](slack-setup.md): create it from `slack/manifest.yaml` | `SLACK_BOT_TOKEN` (xoxb-), `SLACK_APP_TOKEN` (xapp-) | Real delivery plus slash commands and buttons | Free |
| 4 | **Slack channel IDs** | Create `#briefing #ai-news #deals #finance #reading #agent-ops`, then `/invite @agents` in each. Channel name → About → the ID at the bottom. | `SLACK_CHANNEL_*` | Routing. A missing channel means that agent's messages stay dry-run. | — |
| 5 | **Your Slack member ID** | Profile → ⋮ → Copy member ID | `SLACK_ALLOWED_USER_IDS` | Commands are **refused for everyone** until this is set | — |
| 6 | **Money token** | `openssl rand -hex 32`. Put the same value in the Money app's `.env` as `AGENT_API_TOKEN`, and set `AGENT_USER_EMAIL` to your Money login. | `MONEY_API_TOKEN`, `MONEY_API_URL` | Finance agent | — |
| 7 | Dashboard password | Any strong password | `DASHBOARD_PASSWORD` | HTTP Basic auth on the dashboard and `/metrics` (user `admin`) | — |
| 8 | *Optional:* OpenRouter key | openrouter.ai → Keys. Turn **off** "allow training" in privacy settings. | `OPENROUTER_API_KEY` | A third fallback | Free models are limited (about 50 requests/day) |
| 9 | *Optional:* Cloudflare Workers AI | dash.cloudflare.com → AI → Workers AI → API token with "Workers AI: Read" | `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` | A no-training fallback | 10k neurons/day free |
| 10 | *Optional:* Reddit | reddit.com/prefs/apps → "script" app | `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` | r/LocalLLaMA etc. in news. Anonymous Reddit access returns 429. | Free |

## The Money app change (required for finance)

The finance agent reads `GET /api/agent/portfolio` on the Money app (`abhigyanverma/money`).
That endpoint is in your working tree there and **has not been committed**: the repo had
unrelated work in progress, which I left alone. It covers these files:

- `server/routes-agent.js` (new)
- `server/routes-mf.js`: `computeOverview` is now exported
- `server/index.js`: mounts `/api/agent`
- `.env.example` and `docker-compose.yml`: `AGENT_API_TOKEN` and `AGENT_USER_EMAIL`

Endpoint properties:

- **Off unless configured.** It returns 404 when `AGENT_API_TOKEN` is unset.
- **Bearer-token protected.** The token is compared in constant time.
- **GET only.** Any other method gets 405.
- **Not reachable from the internet.** It returns 404 when the request carries Cloudflare headers. A request through the tunnel always carries them and cannot strip them, so it is reachable only container-to-container on the Pi's `web` network.
- **Admin-only RSU data.** RSU data is included only if `AGENT_USER_EMAIL` is the admin user.

> **Heads-up:** the Money repo's uncommitted "Ask Money" analyst calls OpenClaw. If you shut
> OpenClaw down as planned, that feature stops working. Either finish it against this
> platform's gateway, or remove it before committing.

## What you'll still need to decide

- The Pi model and RAM. The design targets 512 MB for this container, but it is untested on the Pi.
- Whether you want amounts in Slack. If so, set `show_amounts: true` in `config/agents/finance.yaml`. The default shows percentages only.
