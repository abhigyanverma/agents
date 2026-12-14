#!/usr/bin/env bash
# Copy the Pi deployment (compose + config + plugins) to the pi-deploy source
# folder /opt/projects/agents. Run from the laptop:
#   scripts/sync-to-pi.sh                    (ssh host rpi-claude)
#   PI_HOST=rpi scripts/sync-to-pi.sh
# Never copies .env: the Pi keeps its own (created once from deploy/pi/.env.example).
set -euo pipefail
cd "$(dirname "$0")/.."
PI_HOST=${PI_HOST:-rpi-claude}
DEST=/opt/projects/agents

stage=$(mktemp -d); trap 'rm -rf "$stage"' EXIT
cp deploy/pi/compose.yaml deploy/pi/.env.example "$stage/"
cp -r config plugins "$stage/"

ssh "$PI_HOST" "mkdir -p $DEST"
rsync -rlt --delete --chmod=D2775,F664 --filter='P .env' "$stage/" "$PI_HOST:$DEST/"
echo "synced to $PI_HOST:$DEST"
echo "next (on the Pi):  sudo pi-deploy check agents && sudo pi-deploy up agents"
