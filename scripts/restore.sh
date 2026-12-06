#!/usr/bin/env bash
# Restore a backup. Stops the platform, keeps the current DB as *.pre-restore,
# verifies integrity, then starts the platform again.
# Usage: scripts/restore.sh data/backups/agentplat-YYYYmmdd-HHMMSS.db [compose-file]
set -euo pipefail
cd "$(dirname "$0")/.."
BACKUP="${1:?path to backup file under data/backups}"
FILE="${2:-compose.yaml}"
[ -f "$BACKUP" ] || { echo "no such file: $BACKUP" >&2; exit 1; }
REL="${BACKUP#data/}"
docker compose -f "$FILE" stop agentplat
docker compose -f "$FILE" run --rm --no-deps agentplat agentplat restore "/app/data/$REL"
docker compose -f "$FILE" start agentplat
echo "restored from $BACKUP (previous DB kept as data/agentplat.pre-restore)"
