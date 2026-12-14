# Raspberry Pi deployment

> Deployed through the Pi's policy-checked wrapper `pi-deploy` (homelab repo,
> `access/`), as compose project `proj-agents`, container `agents`. It joins the
> existing `web` network, binds only `127.0.0.1:8095`, and adds no tunnel route.
> `compose.prod.yaml` (local image build) is kept for a Pi without pi-deploy.

## How it fits pi-deploy

| pi-deploy rule | What `deploy/pi/compose.yaml` does |
|---|---|
| No image builds on the Pi | CI publishes `ghcr.io/abhigyanverma/agents` (amd64 + arm64) on every push to `main`; the Pi pins `sha-<7>` in `.env` |
| State only in named volumes | SQLite and daily backups live in volume `proj-agents_data`; `config/` and `plugins/` are read-only bind mounts |
| No per-service env file | Every setting is passed as `${VAR:-}` from `/opt/projects/agents/.env` |
| Loopback ports, `agents*` names on `web` | `127.0.0.1:8095`, service and container `agents` |

## One-time setup (owner, on the Pi)

```bash
# 1. GHCR pull access: the package is private. Classic PAT with only read:packages
#    (github.com/settings/tokens → Generate new token (classic)). Root pulls the image.
sudo docker login ghcr.io -u abhigyanverma        # paste the PAT as the password

# 2. Secrets: the folder exists after the first sync (below)
sudo cp /opt/projects/agents/.env.example /opt/projects/agents/.env
sudo chmod 600 /opt/projects/agents/.env
sudo nano /opt/projects/agents/.env               # AGENTS_IMAGE, keys, Slack tokens
```

Blank keys are fine to start: with no LLM key the agents run degraded (no LLM
summaries); with no Slack tokens digests are logged, not posted.

## Deploy and upgrade

```bash
# laptop
scripts/sync-to-pi.sh                              # compose + config + plugins → /opt/projects/agents
# Pi: set AGENTS_IMAGE=ghcr.io/abhigyanverma/agents:sha-<new> in .env, then
sudo pi-deploy check agents && sudo pi-deploy up agents   # migrations run at start

# verify
curl -s 127.0.0.1:8095/readyz | python3 -m json.tool
sudo pi-ctl logs agents
```

Rollback = put the previous `sha-…` back in `.env` and `sudo pi-deploy up agents`.
If the bad version ran a migration you need to undo, restore a backup from the
`data` volume (`/app/data/backups/`, 14 daily kept).

## Pi health notes

- **Power:** under-voltage was still logged in 2026-12. Fix the PSU or cable; it's the top cause of SD-card corruption, and this app writes to SQLite daily.
- **Memory:** idles at about 72 MB, peaks at about 140 MB; `mem_limit: 512m` is enforced now that the memory cgroup is on.
- **Backups:** `data/backups/` is on the same SD card. Copy it off-box too.

## Reaching the dashboard from the laptop

The dashboard is bound to localhost on the Pi, which is deliberate. Use Tailscale Serve
(already set up on the Pi) on a spare HTTPS port:

```bash
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8095
# → https://<pi-hostname>.<your-tailnet>.ts.net:8443  (tailnet only)
```

Set `DASHBOARD_PASSWORD` anyway. **Do not** add it to the Cloudflare tunnel.

## Backups off the Pi

The daily backups in `data/backups/` (14 kept) are on the same SD card. Copy them off-box
too, for example with a nightly `rsync` of `data/backups/` to the laptop or a NAS. The Pi
had no backup routine at the last audit.
