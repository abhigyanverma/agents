#!/usr/bin/env bash
# Online, consistent SQLite backup (safe while the platform runs).
# Usage: scripts/backup.sh [compose-file]   e.g. scripts/backup.sh compose.prod.yaml
set -euo pipefail
cd "$(dirname "$0")/.."
FILE="${1:-compose.yaml}"
docker compose -f "$FILE" exec -T agentplat agentplat backup
ls -lh data/backups | tail -5
