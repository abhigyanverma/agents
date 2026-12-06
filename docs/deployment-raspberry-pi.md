# Raspberry Pi deployment

> **Status: not deployed.** This is the runbook for when you're ready. Run every step on
> the Pi yourself. Nothing here changes existing services: the container joins the existing
> `web` network, binds only `127.0.0.1:8095`, and adds no tunnel route.

## Before you start: Pi health

These come from the last on-Pi audit (2026-08):

- **Power:** `vcgencmd get_throttled` showed under-voltage and throttling. Fix the PSU or cable first; it's the top cause of SD-card corruption, and this app writes to SQLite daily.
- **Disk:** the 64 GB SD card was 76 % full. `sudo docker builder prune` frees about 24 GB of build cache. The image needs about 300 MB, and the database grows slowly (MBs per month).
- **Memory:** check with `free -h`. The container idles at about 72 MB and peaks at about 140 MB. `mem_limit: 512m` is ignored unless `cgroup_enable=memory` is in `/boot/firmware/cmdline.txt`.
- **OpenClaw:** stopping it (`cd ~/openclaw && sudo docker compose down`) frees its RAM and its Gemini quota.

## First deploy

```bash
# 1. Code. The repo is private: use a fine-grained read-only token, or gh auth on the Pi.
cd ~/services && git clone https://github.com/abhigyanverma/agents.git && cd agents

# 2. Secrets
cp .env.example .env && chmod 600 .env && nano .env
#    MONEY_API_URL=http://investment-tracker:3001
#    AGENTPLAT_UID=$(id -u)  AGENTPLAT_GID=$(id -g)
mkdir -p data

# 3. Money app: deploy the /api/agent endpoint (commit it there first, see onboarding.md)
cd ~/investment-tracker && git pull
#    add AGENT_API_TOKEN=<same as MONEY_API_TOKEN> and AGENT_USER_EMAIL=<your login> to its .env
sudo docker compose up -d --build        # `up`, not `restart`: env changes need recreate
cd ~/services/agents

# 4. Build and start (arm64 build on the Pi takes a few minutes)
sudo docker compose -f compose.prod.yaml up -d --build
sudo docker builder prune -f              # don't let build cache refill the SD card

# 5. Verify
curl -s 127.0.0.1:8095/readyz | python3 -m json.tool
sudo docker compose -f compose.prod.yaml exec agentplat agentplat providers --ping
sudo docker compose -f compose.prod.yaml exec agentplat agentplat run finance --mode daily
```

## Reaching the dashboard from the laptop

The dashboard is bound to localhost on the Pi, which is deliberate. Use Tailscale Serve
(already set up on the Pi) on a spare HTTPS port:

```bash
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8095
# → https://<pi-hostname>.<your-tailnet>.ts.net:8443  (tailnet only)
```

Set `DASHBOARD_PASSWORD` anyway. **Do not** add it to the Cloudflare tunnel.

## Upgrade

```bash
cd ~/services/agents
scripts/backup.sh compose.prod.yaml
git fetch && git log --oneline HEAD..origin/main    # read what's coming
git pull
sudo docker compose -f compose.prod.yaml up -d --build   # migrations run at start
curl -s 127.0.0.1:8095/readyz
```

## Rollback

```bash
git log --oneline -5
git checkout <previous-good-sha>
sudo docker compose -f compose.prod.yaml up -d --build
# If the bad version ran a migration you need to undo, restore the pre-upgrade backup:
scripts/restore.sh data/backups/agentplat-<ts>.db compose.prod.yaml
```

Images are tagged `agentplat:${AGENTPLAT_VERSION}`. If you set the version per release in
`.env`, the previous image stays available for an instant rollback without rebuilding.

## Backups off the Pi

The daily backups in `data/backups/` (14 kept) are on the same SD card. Copy them off-box
too, for example with a nightly `rsync` of `data/backups/` to the laptop or a NAS. The Pi
had no backup routine at the last audit.
